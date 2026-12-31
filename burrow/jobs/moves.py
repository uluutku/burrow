"""Moved files: the same record under the new place, without uploading anything again."""

import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from ..file_tree import ONLY_IN_CLOUD, FileState
from ..files import size_of
from ..finder import Search
from ..messages import BurrowError, Message, message
from ..paths import disk_root, to_vault, to_windows
from ..vault.extras import Kind
from ..vault.repository import FileNode
from ..worker import CancelledError, Job, NothingToReport, Work
from .refresh import scan_disks
from .remove import remove_records
from .upload import Uploader, cancel_upload, note_start_of_upload, undo_upload
from .verify import has_same_content

if TYPE_CHECKING:
    from ..open_vault import OpenVault

type Moves = tuple[tuple[str, str], ...]
"""Old path in the vault and new path on this computer."""

_MOST_QUICK_LOOKS = 2000


def contents_of(work: Work, paths: Iterable[str]) -> dict[str, Sequence[str]]:
    """The part ids of these files, out of the catalog in Drive."""
    vault = work.vault
    by_snapshot: dict[str, set[str]] = {}
    for path in paths:
        entry = vault.catalog.latest.get(path)
        if entry:
            by_snapshot.setdefault(entry.snapshot, set()).add(path)
    vault.repository.index_ids()
    nodes: list[FileNode] = []
    for snapshot, wanted in by_snapshot.items():
        nodes += vault.repository.files_in(snapshot, only=wanted)
    return {node.path: node.part_ids for node in nodes}


@dataclass(frozen=True)
class CompareTimes(Job):
    """Only the time of these files differs: compares their content, here on this computer."""

    name: ClassVar[str] = "compare-times"
    needs_engine: ClassVar[bool] = False
    can_be_dropped: ClassVar[bool] = True
    paths: tuple[str, ...] = ()

    def run(self, work: Work) -> None:
        catalog = work.vault.catalog
        times = {p: t for p in self.paths if (t := catalog.unclear_times.get(p)) is not None}
        sizes = {path: catalog.latest[path].size for path in times}
        work.step("Comparing files whose time has changed", total=sum(sizes.values()), unit="bytes")
        contents = contents_of(work, times)
        places = work.vault.repository.places_of(p for ids in contents.values() for p in ids)
        same: dict[str, int] = {}
        done = 0

        def on_read(size: int) -> None:
            nonlocal read
            read += size
            work.progress(read)

        try:
            for path, time_here in times.items():
                read = done
                small = catalog.small_copy(path)
                if small and size_of(to_windows(path)) == small.size:
                    if catalog.holds_small_copy(path, lambda _: work.check_cancelled()):
                        same[path] = time_here
                    done += sizes[path]
                    continue
                part_ids = contents.get(path)
                if part_ids is not None:
                    lengths = [places[part_id].plain_length for part_id in part_ids]
                    if has_same_content(
                        *(work, to_windows(path), part_ids, lengths),
                        completely=True,
                        on_read=on_read,
                    ):
                        same[path] = time_here
                done += sizes[path]
        finally:
            if same:
                work.vault.notes.add_compared_times(same)
        if same:
            scan_disks(work)


@dataclass(frozen=True)
class SearchFolder(Job):
    """The user pointed at the folder where their files are now."""

    name: ClassVar[str] = "search-folder"
    needs_engine: ClassVar[bool] = False
    can_be_dropped: ClassVar[bool] = True
    paths: tuple[str, ...] = ()
    folder: str = ""

    def run(self, work: Work) -> None:
        work.step("Searching the folder you chose")
        latest = work.vault.catalog.latest
        search = Search({p: latest[p][:2] for p in self.paths if p in latest})
        search.look_through([self.folder], lambda: work.is_cancelled, size_is_enough=True)
        work.check_cancelled()
        if not search.found:
            raise BurrowError("This folder has no file with the same name and size.")
        work.vault.changes.add_moves(search.found, self.paths)
        raise NothingToReport


@dataclass(frozen=True)
class RecordMoves(Job):
    """Notes the new places, verifies them, and only then lets the old records go."""

    name: ClassVar[str] = "record-moves"
    moves: Moves = ()

    def prepare(self, vault: "OpenVault") -> None:
        note_start_of_upload(vault)
        vault.new_records_can_be_undone = True

    def on_cancel(self, vault: "OpenVault") -> None:
        # Later the new records are the only ones that count, and must not be taken back.
        if vault.new_records_can_be_undone:
            cancel_upload(vault, [file for _, file in self.moves])

    def run(self, work: Work) -> Message:
        return _MoveRecorder(work, self.moves).run()


@dataclass
class _Outcome:
    """What became of the files while the job was running."""

    moved: dict[str, str]
    # Moved on once more; their old records stay.
    gone: dict[str, str]
    different: set[str]
    # New records that must not stay.
    useless_records: set[str]


class _MoveRecorder:
    def __init__(self, work: Work, moves: Moves) -> None:
        self._work = work
        self._vault = work.vault
        self._all_moves = moves

    def run(self) -> Message:
        vault, catalog = self._vault, self._vault.catalog
        moves = {
            old: file
            for old, file in self._all_moves
            if old in catalog.latest
            and catalog.state_now(old) in ONLY_IN_CLOUD
            and os.path.isfile(file)
        }
        if not moves:
            self._look_again()
            if all(os.path.isfile(to_windows(old)) for old, _ in self._all_moves):
                return message("The files are back in their old place. Their records stay.")
            raise BurrowError("The files are no longer where they were found. No record changed.")
        self._work.step("Taking a quick look at the files that were found")
        old_contents = contents_of(self._work, moves)
        different = self._find_obviously_different(moves, old_contents)
        moves = {old: file for old, file in moves.items() if old not in different}
        outcome = _Outcome({}, {}, set(), set())
        if moves:
            outcome = self._record_new_places(moves, old_contents)
        outcome.different |= different
        vault.new_records_can_be_undone = False
        self._work.check_cancelled()
        if outcome.moved or outcome.useless_records:
            # An earlier version would go with its record, so such a record stays for now.
            has_to_stay = catalog.versions.has_to_stay
            outdated = {old for old in outcome.moved if not has_to_stay(old)}
            if outdated or outcome.useless_records:
                remove_records(
                    self._work,
                    outdated | outcome.useless_records,
                    "Taking the records of the old place off the list",
                )
            self._move_sources(outcome.moved)
        return self._report(outcome)

    def _look_again(self) -> None:
        """These files are somewhere else again, so what is missing is searched for anew."""
        self._vault.changes.search_again(old for old, _ in self._all_moves)
        scan_disks(self._work)

    def _find_obviously_different(
        self, moves: Mapping[str, str], contents: Mapping[str, Sequence[str]]
    ) -> set[str]:
        """Spares a long comparison when the beginning or the end is different already."""
        looked_at = [old for old in moves if len(contents.get(old, ())) > 1][:_MOST_QUICK_LOOKS]
        if not looked_at:
            return set()
        places = self._vault.repository.places_of(p for old in looked_at for p in contents[old])
        different = set()
        for old in looked_at:
            lengths = [places[part_id].plain_length for part_id in contents[old]]
            same = has_same_content(
                self._work, moves[old], contents[old], lengths, completely=False
            )
            if same is False:
                different.add(old)
        self._work.check_cancelled()
        return different

    def _record_new_places(
        self, moves: dict[str, str], old_contents: Mapping[str, Sequence[str]]
    ) -> _Outcome:
        vault, catalog = self._vault, self._vault.catalog
        paths_before = set(catalog.latest)
        new_files = [file for file in moves.values() if not self._is_recorded(to_vault(file))]
        if new_files:
            self._upload(new_files, moves)
        self._work.step("Comparing the new records with the old ones")
        new_contents = contents_of(self._work, map(to_vault, moves.values()))
        outcome = _Outcome({}, {}, set(), set())
        for old, file in moves.items():
            new = to_vault(file)
            is_back = os.path.isfile(to_windows(old))
            if not os.path.isfile(file):
                outcome.gone[old] = file
            elif is_back:
                continue
            elif (
                new in new_contents
                and new_contents[new] == old_contents.get(old)
                and self._is_recorded(new)
            ):
                outcome.moved[old] = file
            else:
                outcome.different.add(old)
        for old in {*outcome.gone, *outcome.different}:
            new = to_vault(moves[old])
            if new in catalog.latest and new not in paths_before:
                outcome.useless_records.add(new)
        vault.save()
        return outcome

    def _is_recorded(self, path: str) -> bool:
        record = self._vault.catalog.tree.record(path)
        return (
            path in self._vault.catalog.latest
            and record is not None
            and record.state == FileState.BOTH
            and record.verified
        )

    def _upload(self, new_files: list[str], moves: Mapping[str, str]) -> None:
        """restic reads the files and finds that the vault holds every part of them already."""
        vault = self._vault
        keys = vault.catalog.content_keys
        with_pictures = {
            file
            for old, file in moves.items()
            if old in keys
            and vault.extras.has(Kind.PREVIEWS, keys[old])
            and vault.extras.has(Kind.FRAMES, keys[old])
        }
        try:
            Uploader(self._work, new_files, is_move=True, with_pictures=with_pictures).run()
        except CancelledError:
            raise
        except Exception:
            if not self._work.is_cancelled and not vault.state.cleanup_pending:
                self._take_back(new_files)
            raise

    def _take_back(self, new_files: Sequence[str]) -> None:
        """All or nothing: a move that failed halfway leaves no records behind."""
        cancel_upload(self._vault, new_files)
        self._work.engine.close()
        self._work.engine.open()
        undo_upload(self._work)

    def _move_sources(self, moved: Mapping[str, str]) -> None:
        """An added folder moves along with its files."""
        state = self._vault.state
        state.sources = tuple(
            sorted({_new_place_of(source, moved) or source for source in state.sources})
        )
        self._vault.save()
        scan_disks(self._work)

    def _report(self, outcome: _Outcome) -> Message:
        moved, gone, different = outcome.moved, outcome.gone, outcome.different
        returned = tuple(
            (to_vault(file), to_windows(old))
            for old, file in moved.items()
            if not os.path.isfile(file) and os.path.isfile(to_windows(old))
        )
        if returned:
            self._vault.worker.add(RecordMoves(returned))
            return message(
                "The files went back to their old place meanwhile. Their records follow."
            )
        if gone:
            self._look_again()
            all_are_back = all(os.path.isfile(to_windows(old)) for old in gone)
            if all_are_back and not moved and not different:
                return message("The files are back in their old place. Their records stay.")
            raise BurrowError(
                "{gone:file|files} moved once more meanwhile and kept the old record."
                "{moved:optional: The new place of %n was noted.}",
                gone=len(gone),
                moved=len(moved),
            )
        if different:
            self._vault.notes.add_removed(different)  # Not asked about again.
            raise BurrowError(
                "The new place of {moved:file|files} was noted. {different:file has|files have}"
                " other content than in the vault and kept the old record.",
                moved=len(moved),
                different=len(different),
            )
        return message(
            "The new place of {count:file|files} was noted. The contents are identical,"
            " so nothing was uploaded again.",
            count=len(moved),
        )


def _new_place_of(source: str, moved: Mapping[str, str]) -> str | None:
    """Where an added folder is now, None if it is still there or cannot be known."""
    path = to_vault(source)
    if os.path.exists(source) or not os.path.exists(disk_root(path)):
        return None
    for old, file in moved.items():
        below = old[len(path) :]
        new = to_vault(file)
        if old.startswith(f"{path}/") and new.lower().endswith(below.lower()):
            return to_windows(new[: -len(below)])
    return None
