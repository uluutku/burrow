"""Deleting: here after a full check, in Drive for good, and older versions of changed files."""

import fnmatch
import os
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from send2trash import send2trash

from .. import windows
from ..catalog import count_and_size
from ..file_tree import SAVED_HERE
from ..messages import BurrowError, Message, message
from ..paths import as_pattern, name_of, smallest_cover, to_vault, to_windows
from ..worker import Job, NothingToReport, Work
from .refresh import refresh, scan_disks, synchronize_extras
from .verify import check_files, forget_deleted_packs

if TYPE_CHECKING:
    from ..open_vault import OpenVault

# Deleted data that may stay behind in pieces that still hold something else. Packing those anew
# means downloading and uploading them.
MOST_UNUSED = "1G"
_RECYCLED_AT_ONCE = 200


@dataclass(frozen=True)
class RemoveHere(Job):
    """Only files that pass the full check leave this computer."""

    name: ClassVar[str] = "remove-here"
    paths: tuple[str, ...] = ()
    # Whether files that the recycle bin cannot hold are deleted for good.
    delete_oversized: bool = False

    def run(self, work: Work) -> Message:
        catalog, notes = work.vault.catalog, work.vault.notes
        paths = [path for path in self.paths if path in catalog.latest]

        def is_here(path: str) -> bool:
            return catalog.state_now(path) in SAVED_HERE

        result = check_files(
            work,
            [p for p in paths if is_here(p) and not windows.is_network_drive(to_windows(p))],
        )
        oversized = too_big_for_recycle_bin({path: catalog.size_here(path) for path in result.good})
        fitting = [path for path in result.good if path not in oversized]
        recycled = deleted = 0
        work.step("Moving to the recycle bin", total=len(fitting), unit="files")
        try:
            for start in range(0, len(fitting), _RECYCLED_AT_ONCE):
                work.check_cancelled()
                group = [p for p in fitting[start : start + _RECYCLED_AT_ONCE] if is_here(p)]
                if group:
                    send2trash([to_windows(path) for path in group])
                    notes.add_removed(group)
                    recycled += len(group)
                work.progress(recycled)
            for path in oversized if self.delete_oversized else ():
                work.check_cancelled()
                if is_here(path):
                    os.remove(to_windows(path))
                    notes.add_removed([path])
                    deleted += 1
        finally:
            scan_disks_after_removal(work)
        if result.bad:
            raise BurrowError(
                "{removed:file|files} removed. {bad:file|files} did not pass the check and"
                " stayed: {name} ({reason:text})",
                removed=recycled + deleted,
                bad=len(result.bad),
                **result.describe_first(),
            )
        too_big = 0 if self.delete_oversized else len(oversized)
        return message(
            "{recycled:file|files} checked and moved to the recycle bin."
            "{deleted:optional: %n deleted for good, too big for the bin.}"
            "{too_big:optional: %n left in place, too big for the bin.}"
            "{untouched:optional: %n not touched (changed, or on a network drive).}",
            recycled=recycled,
            deleted=deleted,
            too_big=too_big,
            untouched=len(paths) - recycled - deleted - too_big,
        )


def scan_disks_after_removal(work: Work) -> None:
    """Also after a cancel, because some files may be gone already."""
    work.vault.catalog.scan_disks(lambda *_, **__: None, lambda _: None)


def too_big_for_recycle_bin(sizes: Mapping[str, int]) -> set[str]:
    """Windows would delete these for good without a word. The keys are vault paths."""
    by_disk: dict[str, list[str]] = {}
    for path in sizes:
        by_disk.setdefault(path[1], []).append(path)
    oversized = set()
    for letter, files in by_disk.items():
        room = windows.recycle_bin_capacity(letter)
        for path in sorted(files, key=lambda path: sizes[path]):
            room -= sizes[path]
            if room < 0 and sizes[path]:
                oversized.add(path)
    return oversized


@dataclass(frozen=True)
class RemoveFromCloud(Job):
    name: ClassVar[str] = "remove-from-cloud"
    paths: tuple[str, ...] = ()
    # What the user chose, if these places should no longer be listed either.
    off_the_list: tuple[str, ...] = ()

    def run(self, work: Work) -> Message:
        try:
            return self._remove(work)
        finally:
            if not work.vault.is_closed:  # Otherwise it goes on at the next start.
                state = work.vault.state
                state.removing = tuple(p for p in state.removing if p not in self.paths)
                state.removing_from_list = tuple(
                    p for p in state.removing_from_list if p not in self.off_the_list
                )
                work.vault.save()

    def _remove(self, work: Work) -> Message:
        vault = work.vault
        paths = {path for path in self.paths if path in vault.catalog.latest}
        if not paths:
            return message("There is no file to delete.")
        # The files here are not offered as new ones, neither in their old place nor in a new one.
        moved = map(to_vault, vault.changes.moved_files_among(paths))
        vault.notes.add_declined(paths.union(moved))
        remove_records(work, paths, "Taking the files off the list in Drive")
        if self.off_the_list:
            vault.catalog.take_off_list(self.off_the_list)
            vault.save()
            scan_disks(work)
        left = sum(path in vault.catalog.latest for path in paths)
        if left:
            raise BurrowError("{count:file is|files are} still in Drive.", count=left)
        return message("{count:file|files} deleted from Drive for good.", count=len(paths))


def patterns_for(paths: Collection[str], everything: Iterable[str]) -> tuple[list[str], str | None]:
    """Patterns for restic that hit exactly these paths, and a path they would hit by mistake."""
    patterns = [as_pattern(path) for path in smallest_cover(paths, everything)]
    for pattern in patterns:
        if "?" not in pattern:
            continue
        depth = pattern.count("/") + 1
        matches = re.compile(fnmatch.translate(pattern)).match
        for path in everything:
            if path not in paths and matches("/".join(path.split("/")[:depth])):
                return patterns, path
    return patterns, None


def remove_records(work: Work, paths: set[str], step: str) -> None:
    """Takes these paths out of every snapshot and deletes the pieces nobody needs any more."""
    vault, catalog = work.vault, work.vault.catalog
    patterns, similar = patterns_for(paths, catalog.latest)
    if similar:
        raise BurrowError(
            "Another file has almost the same name, so nothing was deleted: {name}",
            name=name_of(similar),
        )
    work.step(step)
    work.engine.remove_stale_locks()
    empty, rewritten = [], []
    for snapshot_id, snapshot in catalog.snapshots.items():
        nothing_left = paths.issuperset(snapshot.files) and not snapshot.foreign_files
        if nothing_left:
            empty.append(snapshot_id)
        elif not paths.isdisjoint(snapshot.files):
            rewritten.append(snapshot_id)
    if empty:
        _require_deleted(work, work.engine.run("forget", *empty))
    if rewritten:
        keep_what_is_known(vault, rewritten)
        with work.engine.pattern_arguments("--exclude", patterns) as arguments:
            result = work.engine.follow(
                "rewrite", "--forget", *arguments, *rewritten, on_progress=work.progress
            )
        _require_deleted(work, result)
    delete_unused_pieces(work)
    vault.state.damaged_files -= paths
    vault.state.smaller = {p: s for p, s in vault.state.smaller.items() if p not in paths}
    vault.save()
    after_deletion(work)


def keep_what_is_known(vault: "OpenVault", snapshots: Iterable[str]) -> None:
    """For snapshots that restic is about to rewrite.

    A new snapshot only names the one it was made from. What is noted about the first of a chain
    is therefore noted for each link too, before restic makes the next one.
    """
    state, known = vault.state, vault.file_ids
    for snapshot_id in snapshots:
        original = vault.catalog.snapshots[snapshot_id].original
        if original in state.verified:
            state.verified = state.verified | {snapshot_id: state.verified[original]}
        if original in state.replaced_at:
            state.replaced_at = state.replaced_at | {snapshot_id: state.replaced_at[original]}
        known.note(snapshot_id, known.read(original))
    vault.save()


def delete_unused_pieces(work: Work, most_unused: str | None = None) -> None:
    work.step("Deleting pieces in Drive", unit="pieces")
    most_unused = most_unused or MOST_UNUSED
    _require_deleted(
        work,
        work.engine.follow("prune", "--max-unused", most_unused, on_progress=work.progress),
    )


def after_deletion(work: Work) -> None:
    forget_deleted_packs(work)
    refresh(work)
    synchronize_extras(work)
    work.vault.save()


def _require_deleted(work: Work, result) -> None:
    work.check_cancelled()
    if not result.ok:
        raise BurrowError("Deleting failed: {detail}", detail=result.summary)


@dataclass(frozen=True)
class PruneOldVersions(Job):
    """Only the latest version of a file stays, and earlier ones that still have their time."""

    name: ClassVar[str] = "prune-old-versions"
    asked_by_user: bool = False

    def run(self, work: Work) -> Message:
        refresh(work)
        catalog = work.vault.catalog
        old = catalog.old_versions()
        if not old:
            raise NothingToReport
        count, _ = count_and_size(catalog, old)
        work.engine.remove_stale_locks()
        work.step("Deleting older versions of changed files", total=len(old), unit="records")
        complete = [i for i, paths in old.items() if len(paths) == len(catalog.snapshots[i].files)]
        if complete:
            self._require_done(work, work.engine.run("forget", *complete))
        keep_what_is_known(work.vault, old)
        for done, (snapshot_id, paths) in enumerate(old.items()):
            work.check_cancelled()
            work.progress(done)
            if snapshot_id in complete:
                continue
            patterns, similar = patterns_for(paths, catalog.snapshots[snapshot_id].files)
            if similar:
                continue  # restic cannot tell the names apart: rather keep the old version.
            with work.engine.pattern_arguments("--exclude", patterns) as arguments:
                result = work.engine.run("rewrite", "--forget", *arguments, snapshot_id)
            self._require_done(work, result)
        work.step("Deleting pieces in Drive", unit="pieces")
        options = ("--max-unused", MOST_UNUSED)
        self._require_done(work, work.engine.follow("prune", *options, on_progress=work.progress))
        after_deletion(work)
        work.vault.changes.note_old_versions_left()
        if not self.asked_by_user:
            raise NothingToReport
        return message(
            "{count:older version|older versions} deleted from Drive."
            " The latest ones are in place.",
            count=count,
        )

    @staticmethod
    def _require_done(work: Work, result) -> None:
        work.check_cancelled()
        if not result.ok:
            raise BurrowError(
                "The older versions could not be deleted: {detail}"
                " The latest versions of your files are in place.",
                detail=result.summary,
            )
