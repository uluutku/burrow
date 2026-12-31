"""Uploads what is new or changed in the folders the user keeps backed up.

It only ever reads these folders. A file that is deleted there stays in Drive, and so does for a
while the version that a changed file replaces. A folder that cannot be reached is reported and
never taken for an empty one.
"""

import os
import time
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar

from ..file_tree import HERE_AND_IN_CLOUD, FileState
from ..messages import BurrowError, DamagedError, Message, MissingError, message
from ..paths import as_folder, to_vault, to_windows
from ..worker import CancelledError, Job, Work, describe
from .refresh import scan_disks
from .upload import Uploader

if TYPE_CHECKING:
    from ..open_vault import OpenVault

# Whoever saved a file a moment ago may not be done with it. This also makes sure that a file which
# changes during its upload has another time afterwards, so that the change is noticed.
SETTLED_AFTER = 180
_RUNS_REMEMBERED = 30
# So many changes in one folder are not an ordinary day's work. Something may be damaging or locking
# the files, so the user is asked first.
_UNUSUAL_COUNT = 25
_UNUSUAL_SHARE = 0.2


class KeepProblem(StrEnum):
    """Why a kept folder is not backed up completely. The page has a text for each."""

    UNREACHABLE = "unreachable"
    UNREADABLE = "unreadable"
    MANY_CHANGES = "many-changes"


@dataclass(frozen=True)
class KeepFolders(Job):
    """Gives way to everything the user starts, and goes on afterwards."""

    name: ClassVar[str] = "keep"
    can_be_dropped: ClassVar[bool] = True
    counts_as_use: ClassVar[bool] = False
    gives_way: ClassVar[bool] = True
    # Megabytes a second, 0 for no limit.
    limit: float = 0
    # The moment at which it is stopped, 0 for never.
    until: float = 0
    # Then the result is shown like that of every other job.
    asked_by_user: bool = False
    # Told whether this night needs another try.
    on_end: Callable[[bool], None] = lambda _: None

    def on_cancel(self, vault: "OpenVault") -> None:  # noqa: ARG002
        """What is in Drive stays there, and the next night goes on."""
        self.on_end(False)

    def run(self, work: Work) -> Message | None:
        work.engine.use_own_limit(self.limit)
        keeper = _Keeper(work)
        try:
            report = keeper.run()
        except CancelledError:
            if self.until and time.time() >= self.until:
                # Out of time is no failure, unless Drive did not take anything any more.
                is_stuck = bool(work.engine.obstacle)
                text = message("Drive took no more files before the end of the night.")
                note_run(work.vault, text if is_stuck else None)
            raise
        except (BurrowError, OSError, MissingError, DamagedError) as error:
            work.check_cancelled()  # Then it is only what a stopped program leaves behind.
            work.vault.note(f"keep: {type(error).__name__}")
            is_known = isinstance(error, BurrowError)
            note_run(work.vault, error.message if is_known else describe(error))
            self.on_end(not keeper.waits_for_answer)
            if self.asked_by_user:
                raise
            return None
        finally:
            work.engine.use_own_limit(None)
        note_run(work.vault, None)
        self.on_end(False)
        return report if self.asked_by_user else None


class _Keeper:
    def __init__(self, work: Work) -> None:
        self._work = work
        self._vault = work.vault
        # Then another try in the same night would only find the same.
        self.waits_for_answer = False

    def run(self) -> Message:
        self._work.step("Looking at your kept folders")
        folders = tuple(self._vault.state.kept)
        reachable = [folder for folder in folders if os.path.isdir(folder)]
        problems = {f: KeepProblem.UNREACHABLE for f in folders if f not in reachable}
        problems |= {f: KeepProblem.UNREADABLE for f in reachable if self._hides_something(f)}
        scan_disks(self._work)
        unusual = self._find_unusual_folders(reachable)
        problems |= dict.fromkeys(unusual, KeepProblem.MANY_CHANGES)
        going_up = [folder for folder in reachable if folder not in unusual]
        files = [file for folder in going_up for file in self._find_new_files(folder)]
        self._note(problems, checked=reachable)
        count = 0
        if files:
            try:
                result = Uploader(
                    self._work, files, goes_on_at_start=False, keeps_replaced=True
                ).run()
                count = result.verified
                problems |= self._problems_after(result.unreadable, reachable)
            finally:
                gone = [folder for folder in reachable if not os.path.isdir(folder)]
                problems |= dict.fromkeys(gone, KeepProblem.UNREACHABLE)
                self._note(problems)
        self._forget_answers(problems)
        if problems:
            self._raise_first(problems)
        if not count:
            return message("Nothing is new in your kept folders.")
        return message(
            "{count:file|files} uploaded. All pieces in Drive have the right hash.", count=count
        )

    def _find_unusual_folders(self, folders: Collection[str]) -> list[str]:
        vault = self._vault
        accepted = {f for f, known in vault.state.kept.items() if known.changes_accepted}
        unusual = [f for f in folders if f not in accepted and unusual_changes(vault, f)]
        # Files of which only the time is different are compared after this job. Then it may turn
        # out that nothing has changed.
        places = tuple(map(as_folder, unusual))
        is_unclear = any(path.startswith(places) for path in vault.changes.not_compared_yet())
        self.waits_for_answer = bool(unusual) and not is_unclear
        return unusual

    def _forget_answers(self, problems: Collection[str]) -> None:
        """Everything the user agreed to is uploaded. The next time is another question."""
        state = self._vault.state
        state.kept = {
            folder: known if folder in problems else replace(known, changes_accepted=False)
            for folder, known in state.kept.items()
        }

    def _hides_something(self, folder: str) -> bool:
        errors: list[OSError] = []
        for _ in os.walk(folder, onerror=errors.append):
            self._work.check_cancelled()
        return bool(errors)

    def _find_new_files(self, folder: str) -> Iterator[str]:
        declined = self._vault.notes.declined
        latest = time.time() - SETTLED_AFTER
        below = as_folder(folder)
        for path, record in self._vault.catalog.tree.files.items():
            is_new = record.state in (FileState.LOCAL, FileState.CHANGED)
            needs_upload = is_new or (record.state == FileState.BOTH and not record.verified)
            if not path.startswith(below) or not needs_upload or path in declined:
                continue
            self._work.check_cancelled()
            file = to_windows(path)
            try:
                if os.stat(file).st_mtime <= latest:
                    open(file, "rb").close()  # Fails while another program is writing it.
                    yield file
            except OSError:
                continue  # It keeps waiting.

    def _problems_after(
        self, unreadable: Collection[str], folders: Collection[str]
    ) -> dict[str, KeepProblem]:
        still_there = [file for file in unreadable if os.path.exists(file)]
        return {
            folder: KeepProblem.UNREADABLE
            for folder in folders
            if any(to_vault(file).startswith(as_folder(folder)) for file in still_there)
        }

    def _note(self, problems: dict[str, KeepProblem], checked: Collection[str] = ()) -> None:
        state = self._vault.state
        now = datetime.now().isoformat(timespec="seconds")
        state.kept = {
            folder: replace(
                known,
                checked=now if folder in checked else known.checked,
                problem=str(problems.get(folder, "")),
            )
            for folder, known in state.kept.items()
        }
        self._vault.catalog.revision += 1
        self._vault.save()

    @staticmethod
    def _raise_first(problems: dict[str, KeepProblem]) -> None:
        folder, problem = next(iter(problems.items()))
        if problem == KeepProblem.UNREACHABLE:
            raise BurrowError("{name} is not reachable.", name=folder)
        if problem == KeepProblem.MANY_CHANGES:
            raise BurrowError(
                "Unusually many files in {name} have changed, so nothing was uploaded from there.",
                name=folder,
            )
        raise BurrowError("Some files in {name} could not be read.", name=folder)


def unusual_changes(vault: "OpenVault", folder: str) -> tuple[int, int] | None:
    """How many of the files that are here and in Drive have changed, if that is suspicious."""
    tree, place = vault.catalog.tree, as_folder(folder)
    changed = tree.count(place, FileState.CHANGED)
    total = tree.count(place, *HERE_AND_IN_CLOUD)
    is_unusual = changed >= _UNUSUAL_COUNT and changed >= _UNUSUAL_SHARE * total
    return (changed, total) if is_unusual else None


def note_run(vault: "OpenVault", problem: Message | None) -> None:
    state = vault.state
    runs = state.keep_runs
    if runs and problem and not runs[-1][1]:
        runs = runs[:-1]  # Only the last one of several tries in a row says something.
    now = datetime.now().isoformat(timespec="seconds")
    state.keep_runs = (*runs, (now, not problem))[-_RUNS_REMEMBERED:]
    state.keep_failure = problem.to_json() if problem else None
    vault.save()
