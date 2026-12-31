"""Making videos smaller: the same picture in a newer format, which takes the place of the old file.

The old file is replaced in one step at the very end, under its own name. Until then it is whole,
and from then on the new one is, so there is no moment at which a crash could lose the video.
"""

import hashlib
import os
import secrets
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar

from .. import windows
from ..encoder import OnProgress
from ..files import remove_if_there
from ..finder import TEMPORARY_FOLDER_NAME
from ..messages import BurrowError, Message, message
from ..paths import UNFINISHED, to_vault
from ..shrink_plan import Fingerprint, fingerprint, is_own_file
from ..video_rules import (
    VideoFacts,
    WhyNot,
    difference,
    expected_size,
    extension_of,
    saves_too_little,
    why_not,
)
from ..worker import CancelledError, Job, NothingToReport, Work
from .remove import scan_disks_after_removal
from .restore import KEPT_FREE
from .upload import Upload

if TYPE_CHECKING:
    from ..open_vault import OpenVault

_BLOCK = 4 * 1024**2
# Playing the new file once takes much less time than making it.
_SHARE_OF_ENCODING = 0.9


class Refusal(StrEnum):
    """What went wrong with a video, in words for the user. The video stays as it is."""

    NOT_OWN_FILE = "it is a link, or not on a disk of this computer"
    CHANGED = "it has changed meanwhile"
    NO_ROOM = "there is not enough room for the new file"
    BAD_RESULT = "the new file did not pass the check"
    IN_USE = "it is gone, or another program is using it"


class _LeftAloneError(Exception):
    def __init__(self, reason: WhyNot | Refusal) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ShrinkVideos(Job):
    name: ClassVar[str] = "shrink"
    needs_engine: ClassVar[bool] = False
    # Windows paths. The state of the vault holds what the user agreed to for each of them.
    files: tuple[str, ...] = ()

    def on_cancel(self, vault: "OpenVault") -> None:
        vault.forget_shrinking(self.files)

    def run(self, work: Work) -> Message:
        return _Shrinker(work, self.files).run()


class _Shrinker:
    def __init__(self, work: Work, files: tuple[str, ...]) -> None:
        self._work = work
        self._vault = work.vault
        agreed = work.vault.state.shrinking
        self._videos = {file: agreed[file] for file in files if file in agreed}
        self._saved: dict[str, int] = {}
        self._unsuitable = 0
        self._refused: dict[str, Refusal] = {}

    def run(self) -> Message:
        work, vault = self._work, self._vault
        total = sum(size for size, _ in self._videos.values())
        work.step("Making videos smaller", total=total, unit="bytes")
        _delete_temporary_files()
        done = 0
        try:
            for file, agreed in self._videos.items():
                self._shrink_or_leave(_Replacement(work, file, agreed, done))
                done += agreed[0]
                vault.forget_shrinking([file])
        finally:
            _delete_temporary_files()
            if not vault.is_closed:
                self._bring_up_to_date()
        return self._report()

    def _shrink_or_leave(self, video: "_Replacement") -> None:
        try:
            self._saved[video.file] = video.make()
        except _LeftAloneError as left_alone:
            reason = left_alone.reason
            if isinstance(reason, Refusal):
                self._refused[video.file] = reason
            elif reason != WhyNot.COMPACT:  # Otherwise it was replaced right before a crash.
                self._unsuitable += 1
        except OSError as error:
            self._vault.note(f"shrink: {type(error).__name__} {error.winerror}")
            self._refused[video.file] = Refusal.IN_USE

    def _bring_up_to_date(self) -> None:
        """Also after a cancel, for the videos that are done."""
        scan_disks_after_removal(self._work)
        in_drive = [file for file in self._saved if to_vault(file) in self._vault.catalog.latest]
        if in_drive:
            self._vault.worker.add(Upload(tuple(in_drive)))

    def _report(self) -> Message:
        if self._refused:
            file, reason = next(iter(self._refused.items()))
            raise BurrowError(
                "{count:video|videos} made smaller, {refused:video|videos} stayed as before:"
                " {name} ({reason:text})",
                count=len(self._saved),
                refused=len(self._refused),
                name=os.path.basename(file),
                reason=reason,
            )
        if not self._saved and not self._unsuitable:
            raise NothingToReport
        return message(
            "{count:video|videos} made smaller, which freed {saved:size}."
            "{unsuitable:optional: %n stayed as before, since little would be saved.}",
            count=len(self._saved),
            saved=sum(self._saved.values()),
            unsuitable=self._unsuitable,
        )


class _Replacement:
    """One video on its way to a smaller one."""

    def __init__(self, work: Work, file: str, agreed: Fingerprint, bytes_before: int) -> None:
        self.file = file
        self._work = work
        self._vault = work.vault
        self._agreed = agreed
        self._size = agreed[0]
        self._bytes_before = bytes_before

    def make(self) -> int:
        """Returns how many bytes were saved. Raises if the video stays as it is."""
        if not is_own_file(self.file):
            raise _LeftAloneError(Refusal.NOT_OWN_FILE)
        copy = f"{self.file}{UNFINISHED}"
        remove_if_there(copy)  # From an attempt that was interrupted.
        facts = self._vault.encoder.read_facts(self.file)
        reason = why_not(self.file, os.path.getsize(self.file), facts)
        if reason or not facts:
            raise _LeftAloneError(reason or WhyNot.UNREADABLE)
        self._require_unchanged()
        self._require_room(expected_size(facts))
        with _temporary_file(self.file, self._size) as new:
            self._encode(new, facts)
            self._check(new, facts)
            try:
                self._copy(new, copy)
                self._replace(copy)
            finally:
                remove_if_there(copy)
        return self._size - os.path.getsize(self.file)

    def _encode(self, new: str, facts: VideoFacts) -> None:
        self._show(message("Making smaller: {name}", name=os.path.basename(self.file)))
        report = self._progress(facts, 0, _SHARE_OF_ENCODING)

        def on_progress(seconds: float, size: int) -> None:
            report(seconds, size)
            if saves_too_little(self._size, size):
                self._give_up()

        if not self._vault.encoder.make_smaller(self.file, new, on_progress):
            raise _LeftAloneError(WhyNot.UNREADABLE)
        if saves_too_little(self._size, os.path.getsize(new)):
            self._give_up()

    def _give_up(self) -> None:
        self._vault.notes.add_incompressible(self.file, self._size)
        raise _LeftAloneError(WhyNot.LITTLE_SAVING)

    def _check(self, new: str, facts: VideoFacts) -> None:
        self._show(message("Checking the new file: {name}", name=os.path.basename(self.file)))
        encoder = self._vault.encoder
        problem = difference(facts, encoder.read_facts(new))
        report = self._progress(facts, _SHARE_OF_ENCODING, 1)
        if not problem and not encoder.plays_completely(new, report):
            problem = "does not play to the end"
        if problem:
            self._vault.note(f"shrink: {problem}")
            raise _LeftAloneError(Refusal.BAD_RESULT)

    def _copy(self, new: str, copy: str) -> None:
        """Puts the new file next to the old one, and reads it back."""
        self._require_room(os.path.getsize(new))
        written = hashlib.sha256()
        with open(new, "rb") as source, open(copy, "wb") as target:
            while block := source.read(_BLOCK):
                self._require_running()
                written.update(block)
                target.write(block)
            target.flush()
            os.fsync(target.fileno())  # The old file goes next, so this one must be on the disk.
        with open(copy, "rb") as file:
            is_same = hashlib.file_digest(file, "sha256").digest() == written.digest()
        if not is_same:
            raise _LeftAloneError(Refusal.BAD_RESULT)

    def _replace(self, copy: str) -> None:
        """If the video is in Drive, its new version is noted for the upload first."""
        vault, state = self._vault, self._vault.state
        modified = self._agreed[1]
        os.utime(copy, ns=(modified, modified))
        is_new_version = (
            to_vault(self.file) in vault.catalog.latest and self.file not in state.unfinished
        )
        self._require_running()
        if is_new_version:
            state.unfinished = (*state.unfinished, self.file)
            vault.save()
        try:
            self._require_unchanged()
            os.replace(copy, self.file)
        except (OSError, _LeftAloneError):
            if is_new_version:
                state.unfinished = tuple(f for f in state.unfinished if f != self.file)
            raise

    # ---------------------------------------------------------------- on the way

    def _require_running(self) -> None:
        self._work.check_cancelled()
        if self._vault.is_closed:
            raise CancelledError

    def _require_unchanged(self) -> None:
        if fingerprint(self.file) != self._agreed:
            raise _LeftAloneError(Refusal.CHANGED)

    def _require_room(self, size: int) -> None:
        if shutil.disk_usage(self.file[:3]).free < size + KEPT_FREE:
            raise _LeftAloneError(Refusal.NO_ROOM)

    def _show(self, text: Message) -> None:
        step = self._work.current_step
        if step:
            self._work.show_step(replace(step, text=text))

    def _progress(self, facts: VideoFacts, start: float, end: float) -> OnProgress:
        """Counts the video as done from one share to the other while ffmpeg goes through it."""

        def report(seconds: float, _: int) -> None:
            self._require_running()
            share = start + (end - start) * min(1, seconds / facts.seconds)
            self._work.progress(self._bytes_before + int(share * self._size))

        return report


# ---------------------------------------------------------------- temporary files


def temporary_folder(letter: str) -> str:
    return f"{letter}:\\{TEMPORARY_FOLDER_NAME}"


@contextmanager
def _temporary_file(file: str, size: int) -> Iterator[str]:
    """On another disk if there is one with room, so that reading and writing do not compete."""
    own_letter = file[0].upper()
    disks = sorted(windows.fixed_disks(), key=lambda d: (d.letter == own_letter, -d.free))
    for disk in disks:
        # The copy next to the old file needs room on its disk too.
        needed = size * 2 if disk.letter == own_letter else size
        if disk.free < needed + KEPT_FREE:
            continue
        folder = temporary_folder(disk.letter)
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError:
            continue
        new = os.path.join(folder, f"{secrets.token_hex(8)}{extension_of(file)}")
        try:
            yield new
        finally:
            remove_if_there(new)
        return
    raise _LeftAloneError(Refusal.NO_ROOM)


def _delete_temporary_files() -> None:
    """Also those of a run that was interrupted. Only one job runs at a time."""
    for disk in windows.fixed_disks():
        shutil.rmtree(temporary_folder(disk.letter), ignore_errors=True)
