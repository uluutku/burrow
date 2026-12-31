"""Notices what changed on this computer and asks before anything happens in the vault."""

import os
import secrets
import threading
import time
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from . import windows
from .catalog import count_and_size
from .file_tree import HERE_AND_IN_CLOUD, IN_CLOUD, ONLY_IN_CLOUD, FileState
from .finder import Search, group_moves
from .jobs.keep import KeepFolders, KeepProblem, unusual_changes
from .jobs.moves import CompareTimes, Moves, RecordMoves
from .jobs.refresh import Refresh, ScanDisks
from .jobs.remove import PruneOldVersions
from .jobs.upload import Upload
from .paths import as_folder, folder_of, to_vault, to_windows
from .worker import Job

if TYPE_CHECKING:
    from .open_vault import OpenVault


@dataclass(frozen=True)
class MoveQuestion:
    """These files seem to have moved: may their records follow?"""

    old_folder: str
    new_folder: str
    moves: Moves
    size: int
    # The new place is recorded already, so the old record is only in the way.
    is_recorded_twice: bool
    # Files of the same folder that have other content in the new place.
    different: int
    id: str = field(default_factory=lambda: secrets.token_hex(4))

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": "moved",
            "id": self.id,
            "old_folder": _shown(self.old_folder),
            "new_folder": _shown(self.new_folder),
            "count": len(self.moves),
            "size": self.size,
            "different": self.different,
            "is_recorded_twice": self.is_recorded_twice,
            "file": self.moves[0][1] if len(self.moves) == 1 else "",
        }


def _shown(folder: str) -> str:
    return to_windows(folder) if len(folder) > 1 else folder


class Changes:
    LONGEST_SEARCH_SECONDS = 90
    SECONDS_BETWEEN_LOOKS = 20

    def __init__(self, vault: "OpenVault") -> None:
        self._vault = vault
        self._moves: list[MoveQuestion] = []
        # Lost files with the state they were in when they were searched for.
        self._searched: set[tuple[str, FileState]] = set()
        self._is_searching = False
        self._compared: set[tuple[str, int]] = set()
        self._new_files: list[str] = []
        self._answered_new_files: set[str] = set()
        # How many old versions there are and how big they are.
        self._old_versions: tuple[int, int] | None = None
        self._old_versions_left: tuple[int, int] | None = None
        # Kept folders with many changes, for which the user wants to look first.
        self._undecided: set[str] = set()

    @property
    def is_searching(self) -> bool:
        return self._is_searching

    # ---------------------------------------------------------------- after every job

    def after_job(self, job: Job) -> None:
        if not self._vault.catalog.is_loaded:
            return
        self._drop_outdated_notes()
        if isinstance(job, KeepFolders):
            self._undecided.clear()  # Another night, another question.
        if isinstance(job, Refresh | Upload | RecordMoves | KeepFolders):
            self._look_for_old_versions(after_refresh=isinstance(job, Refresh))
        self._compare_unclear_times()
        self._update_move_questions()
        self._start_search()

    def _drop_outdated_notes(self) -> None:
        tree, notes = self._vault.catalog.tree, self._vault.notes
        here_again = (None, *HERE_AND_IN_CLOUD)
        notes.drop_outdated(
            removed=[path for path in notes.removed if tree.state(path) in here_again],
            declined=[path for path in notes.declined if tree.state(path) in IN_CLOUD],
            not_found=[path for path in notes.not_found if tree.state(path) in here_again],
        )

    def _look_for_old_versions(self, *, after_refresh: bool) -> None:
        vault = self._vault
        vault.catalog.versions.note_time()
        old = vault.catalog.old_versions()
        found = count_and_size(vault.catalog, old)
        if not old:
            self._old_versions = None
            if after_refresh and not vault.state.prune_old_versions:
                vault.state.prune_old_versions = True
                vault.save()
        elif found != self._old_versions_left:
            if vault.state.prune_old_versions:
                vault.worker.add(PruneOldVersions(), unless_waiting=True)
            else:
                self._old_versions = found

    def note_old_versions_left(self) -> None:
        """Those that restic cannot remove on their own are not tried again every time."""
        catalog = self._vault.catalog
        self._old_versions_left = count_and_size(catalog, catalog.old_versions())

    def not_compared_yet(self) -> list[str]:
        """Files of which only the time is different, as far as anybody knows."""
        unclear = self._vault.catalog.unclear_times
        return [path for path, when in unclear.items() if (path, when) not in self._compared]

    def _compare_unclear_times(self) -> None:
        unclear, new = self._vault.catalog.unclear_times, self.not_compared_yet()
        if new:
            self._compared |= {(path, unclear[path]) for path in new}
            self._vault.worker.add(CompareTimes(tuple(new)))

    def _update_move_questions(self) -> None:
        catalog = self._vault.catalog
        still_open = []
        for question in self._moves:
            moves = tuple(m for m in question.moves if catalog.tree.state(m[0]) in ONLY_IN_CLOUD)
            if moves:
                size = sum(catalog.latest[old].size for old, _ in moves)
                still_open.append(replace(question, moves=moves, size=size))
        self._moves = still_open
        # Was here again in between: search anew when it goes once more.
        self._searched = {s for s in self._searched if catalog.tree.state(s[0]) == s[1]}

    # ---------------------------------------------------------------- searching for moved files

    def search_again(self, paths: Iterable[str]) -> None:
        paths = set(paths)
        self._searched = {searched for searched in self._searched if searched[0] not in paths}

    def _start_search(self) -> None:
        vault = self._vault
        if self._is_searching:
            return
        lost = {
            path: record.state
            for path, record in vault.catalog.tree.files.items()
            if record.state in ONLY_IN_CLOUD
            and path not in vault.notes.removed
            and (path, record.state) not in self._searched
            # Its record cannot go yet, so the question can wait.
            and not vault.catalog.versions.has_to_stay(path)
        }
        if lost:
            self._searched |= set(lost.items())
            self._run_in_background(self._search, lost)
        elif not vault.state.file_ids_recorded:
            self._run_in_background(self._record_file_ids)

    def _run_in_background(self, function: Any, *arguments: Any) -> None:
        self._is_searching = True

        def run() -> None:
            try:
                function(*arguments)
            except Exception as error:  # noqa: BLE001 - only a question is missing then
                self._vault.note(f"search: {type(error).__name__} {str(error)[:80]}")
            finally:
                self._is_searching = False

        threading.Thread(target=run, daemon=True).start()

    def _search(self, lost: Mapping[str, FileState]) -> None:
        """Reads only names, sizes and times."""
        vault = self._vault
        latest = vault.catalog.latest
        disks = {
            serial: letter
            for letter in windows.local_disks()
            if (serial := windows.disk_serial(letter)) is not None
        }
        known_places = self._ask_windows(lost, disks)
        # Files on a disk that is not connected are only looked for if that disk is here after all.
        wanted = {
            path: latest[path][:2]
            for path, state in lost.items()
            if path in latest and (state == FileState.CLOUD or path in known_places)
        }
        search = Search(wanted)
        search.check_known_places({p: f for p, f in known_places.items() if p in wanted})
        not_found_before = vault.notes.recently_not_found(disks)
        open_paths = wanted.keys() - search.found.keys() - not_found_before
        until = time.time() + self.LONGEST_SEARCH_SECONDS
        if open_paths:
            full_search = Search({path: wanted[path] for path in open_paths})
            full_search.look_through(
                vault.search_roots or [f"{letter}:\\" for letter in disks.values()],
                lambda: vault.is_closed or time.time() > until,
                skipped=(vault.folder, vault.buffer_folder),
            )
            search.found |= full_search.found
        if vault.is_closed:
            return
        if open_paths and time.time() < until:
            vault.notes.note_search((not_found_before | open_paths) - search.found.keys(), disks)
        self.add_moves(search.found, lost)

    def _ask_windows(self, lost: Iterable[str], disks: Mapping[int, str]) -> dict[str, str]:
        """Places by file number, and by the disk having another letter now."""
        ids, serials = self._vault.file_ids.read_all(), self._vault.state.disk_serials
        by_letter: dict[str, list[str]] = {}
        for path in lost:
            by_letter.setdefault(path[1], []).append(path)
        places: dict[str, str] = {}
        for letter, paths in by_letter.items():
            letter_now = disks.get(serials.get(letter, -1))
            if letter_now == letter:
                by_id = {ids[path]: path for path in paths if path in ids}
                found = windows.paths_by_file_id(letter, by_id)
                places |= {by_id[file_id]: file for file_id, file in found.items()}
            elif letter_now:
                places |= {path: letter_now + to_windows(path)[1:] for path in paths}
        return places

    def _record_file_ids(self) -> None:
        """Once, for files that were uploaded on another computer or by an older version."""
        vault = self._vault
        known = vault.file_ids.read_all()
        vault.file_ids.note_files(
            path
            for path, record in list(vault.catalog.tree.files.items())
            if record.state == FileState.BOTH and path not in known
        )
        vault.state.file_ids_recorded = True
        if not vault.is_closed:
            vault.save()

    def add_moves(self, found: Mapping[str, str], searched: Collection[str]) -> None:
        catalog, notes = self._vault.catalog, self._vault.notes
        # Deleted from Drive while the search was running: nothing to ask, and not a new file.
        deleted = {old for old in found if old not in catalog.latest and old in notes.declined}
        if deleted:
            notes.add_declined(to_vault(found[old]) for old in deleted)
            found = {old: file for old, file in found.items() if old not in deleted}
        questions = []
        for group in group_moves(found):
            old, new = group.old_folder, group.new_folder
            different = [
                path
                for path in searched
                if old != new
                and path not in found
                and path.startswith(f"{old}/")
                and os.path.isfile(to_windows(new + path[len(old) :]))
            ]
            recorded = all(
                catalog.tree.state(to_vault(file)) == FileState.BOTH for _, file in group.files
            )
            size = sum(catalog.latest[o].size for o, _ in group.files if o in catalog.latest)
            questions.append(MoveQuestion(old, new, group.files, size, recorded, len(different)))
        kept = [q for q in self._moves if not any(old in found for old, _ in q.moves)]
        self._moves = kept + questions

    # ---------------------------------------------------------------- new files in added folders

    def watch_folders(self) -> None:
        """A new file is only reported when it no longer grows and nobody is writing it."""
        sizes_before: dict[str, tuple[int, int]] = {}
        next_look = 0.0
        while not self._vault.is_closed:
            time.sleep(1)
            vault = self._vault
            is_ready = vault.catalog.is_loaded and not vault.worker.is_busy
            if not is_ready or time.time() < next_look:
                continue
            started = time.time()
            try:
                sizes_before = self._look_at_folders(sizes_before)
            except Exception as error:  # noqa: BLE001 - tried again soon
                vault.note(f"watcher: {type(error).__name__} {str(error)[:60]}")
            # Big folders are looked at less often, so that this stays unnoticeable.
            pause = max(self.SECONDS_BETWEEN_LOOKS, 30 * (time.time() - started))
            next_look = time.time() + pause

    def _look_at_folders(
        self, sizes_before: Mapping[str, tuple[int, int]]
    ) -> dict[str, tuple[int, int]]:
        vault, catalog, tree = self._vault, self._vault.catalog, self._vault.catalog.tree
        sources = [source for source in vault.state.sources if os.path.isdir(source)]
        sizes: dict[str, tuple[int, int]] = {}
        uploaded_here: set[str] = set()
        complete: list[str] = []
        for source in sources:
            for file, path in catalog.files_in_source(source):
                if path in catalog.latest:
                    uploaded_here.add(path)
                    continue
                if path in vault.notes.declined or path in self._answered_new_files:
                    continue
                try:
                    stat = os.stat(file)
                    sizes[path] = stat.st_size, stat.st_mtime_ns
                    if sizes_before.get(path) == sizes[path]:
                        open(file, "rb").close()  # Fails while another program is writing it.
                        complete.append(path)
                except OSError:
                    continue
        if vault.is_closed:
            return {}
        outdated = [question for question in self._moves if self._is_outdated(question)]
        if outdated:
            self.search_again(old for question in outdated for old, _ in question.moves)
            self._moves = [question for question in self._moves if question not in outdated]
        folders = tuple(f"{to_vault(source)}/" for source in sources)
        something_changed = (
            outdated
            or any(tree.state(path) == FileState.CLOUD for path in uploaded_here)
            or any(path not in tree.files for path in complete)
            or any(
                record.state in HERE_AND_IN_CLOUD
                and path not in uploaded_here
                and path.startswith(folders)
                for path, record in tree.files.items()
            )
        )
        if something_changed:
            vault.worker.add(ScanDisks(), unless_waiting=True)
        self._new_files = sorted(complete)
        return sizes

    @staticmethod
    def _is_outdated(question: MoveQuestion) -> bool:
        """The files moved once more, or back, before the question was answered."""
        old, file = question.moves[0]
        return not os.path.isfile(file) or os.path.isfile(to_windows(old))

    # ---------------------------------------------------------------- questions and answers

    def questions(self) -> list[dict[str, Any]]:
        """What the page asks. Nothing here happens by itself."""
        questions = [*self._ask_about_many_changes(), *(q.to_json() for q in self._moves)]
        new_files = self._open_new_files()
        if new_files:
            tree = self._vault.catalog.tree
            is_one_disk = len({path[1] for path in new_files}) == 1
            shared = os.path.commonpath([folder_of(p) for p in new_files]) if is_one_disk else ""
            questions.append(
                {
                    "kind": "new",
                    "count": len(new_files),
                    "size": sum(tree.files[path].size for path in new_files),
                    "folder": _shown(shared.replace("\\", "/")) if shared else "",
                }
            )
        if self._old_versions:
            count, size = self._old_versions
            questions.append({"kind": "old-versions", "count": count, "size": size})
        return questions

    def _ask_about_many_changes(self) -> Iterable[dict[str, Any]]:
        if self._vault.worker.is_waiting_or_running(CompareTimes):
            return  # Perhaps nothing has changed at all.
        for folder, known in self._vault.state.kept.items():
            is_open = known.problem == KeepProblem.MANY_CHANGES and not known.changes_accepted
            if not is_open or folder in self._undecided:
                continue
            found = unusual_changes(self._vault, folder)
            if found:
                changed, total = found
                yield {"kind": "many-changes", "folder": folder, "count": changed, "total": total}

    def answer_many_changes(self, folder: str, accepted: bool) -> None:
        state = self._vault.state
        if not accepted:
            self._undecided.add(folder)
        elif folder in state.kept:
            known = replace(state.kept[folder], changes_accepted=True)
            state.kept = {**state.kept, folder: known}
            self._vault.save()

    def _open_new_files(self) -> list[str]:
        if self._is_searching or self._vault.worker.is_waiting_or_running(Upload):
            return []
        moved = {file for question in self._moves for _, file in question.moves}
        tree = self._vault.catalog.tree
        kept = tuple(map(as_folder, self._vault.state.kept))
        return [
            path
            for path in self._new_files
            if tree.state(path) == FileState.LOCAL
            and to_windows(path) not in moved
            and not path.startswith(kept)  # These go up without a question.
        ]

    def answer_move(self, question_id: str, accepted: bool) -> None:
        question = next((q for q in self._moves if q.id == question_id), None)
        if not question:
            return
        self._moves = [q for q in self._moves if q is not question]
        if accepted:
            self._vault.worker.add(RecordMoves(question.moves))
        else:
            self._vault.notes.add_removed(old for old, _ in question.moves)

    def answer_new_files(self, accepted: bool) -> None:
        new_files, self._new_files = self._new_files, []
        self._answered_new_files |= set(new_files)
        files = tuple(file for p in new_files if os.path.exists(file := to_windows(p)))
        if accepted and files:
            self._vault.worker.add(Upload(files))

    def answer_old_versions(self, accepted: bool) -> None:
        self._old_versions_left, self._old_versions = self._old_versions, None
        if accepted:
            self._old_versions_left = None
            self._vault.state.prune_old_versions = True
            self._vault.save()
            self._vault.worker.add(PruneOldVersions(asked_by_user=True))

    def moved_files_among(self, paths: Collection[str]) -> list[str]:
        """Files here that were found for these records and wait for an answer."""
        return [file for question in self._moves for old, file in question.moves if old in paths]
