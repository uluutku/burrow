"""Which files are in the vault, and where each of them is on this computer."""

import hashlib
import json
import os
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, field
from typing import NamedTuple

from . import finder
from .file_tree import FileRecord, FileState, FileTree
from .notes import Notes
from .paths import (
    as_folder,
    disk_root,
    files_below,
    folder_of,
    is_disk_connected,
    is_video,
    name_of,
    to_vault,
    to_windows,
    was_backed_up_here,
)
from .vault.extras import Extras, Kind
from .vault.repository import Repository
from .vault.sealing import Sealer
from .vault.state import SmallCopy, VaultState
from .versions import EarlierVersions
from .windows import disk_serial, is_network_drive

# Marks snapshots in Drive whose replaced versions stay for a while.
KEEPS_REPLACED_TAG = "keeps-replaced"

type Report = Callable[..., None]
"""Tells the user what is being done: report("Reading the list", total=12)."""


_BLOCK = 4 * 1024**2


class Entry(NamedTuple):
    """The copy of a file in one snapshot."""

    size: int
    modified: str
    snapshot: str


@dataclass
class Snapshot:
    time: str
    # restic gives a rewritten snapshot a new id and notes here which one it was made from.
    original: str
    files: dict[str, Entry] = field(default_factory=dict)
    content_keys: dict[str, str] = field(default_factory=dict)
    # Files that another program or another system put into it.
    foreign_files: int = 0
    # What it replaced stays in Drive for a while.
    keeps_replaced: bool = False


class Catalog:
    def __init__(
        self,
        state: VaultState,
        repository: Repository,
        extras: Extras,
        sealer: Sealer,
        notes: Notes,
    ) -> None:
        self._state = state
        self._repository = repository
        self._extras = extras
        self._sealer = sealer
        self._notes = notes
        self.snapshots: dict[str, Snapshot] = {}
        # The newest copy of every file, and the names of video contents.
        self.latest: dict[str, Entry] = {}
        self.versions = EarlierVersions(state)
        self.content_keys: dict[str, str] = {}
        self.tree = FileTree({})
        # Counts up with every change, so that the page knows when to ask again.
        self.revision = 0
        # Files of the right size whose time differs: only their content can tell.
        self.unclear_times: dict[str, int] = {}
        self.is_loaded = False

    # ---------------------------------------------------------------- what is in the vault

    def load_known(self) -> None:
        """What was known last time, so that the list is there before Drive has answered."""
        known = [name for name in self._extras.names(Kind.NAMES) if len(name) == 64]
        self._use_snapshots({snapshot: self._load_snapshot(snapshot) for snapshot in known})

    def load(self, report: Report, progress: Callable[[int], None]) -> None:
        """Snapshots never change, so only new ones are read."""
        report("Reading the list in Drive")
        self._use_snapshots(
            {
                snapshot: self.snapshots.get(snapshot)
                or self._load_snapshot(snapshot)
                or self._read_snapshot(snapshot, report, progress)
                for snapshot in self._repository.snapshot_ids()
            }
        )
        self.versions.note_time()

    def _use_snapshots(self, snapshots: dict[str, Snapshot | None]) -> None:
        found = {snapshot_id: item for snapshot_id, item in snapshots.items() if item}
        self.snapshots = dict(
            sorted(found.items(), key=lambda pair: finder.to_timestamp(pair[1].time))
        )
        latest: dict[str, Entry] = {}
        for snapshot in self.snapshots.values():
            latest.update(snapshot.files)
        self.latest = latest
        self.versions.use(self.snapshots)
        self.content_keys = {
            path: key
            for snapshot_id, snapshot in self.snapshots.items()
            for path, key in snapshot.content_keys.items()
            if latest[path].snapshot == snapshot_id
        }

    def _load_snapshot(self, snapshot_id: str) -> Snapshot | None:
        """The names in a snapshot, from its sealed list."""
        data = self._extras.read_names(snapshot_id)
        if data is None:
            return None
        listed = json.loads(data)
        snapshot = Snapshot(
            listed["time"], listed["original"], keeps_replaced=listed.get("keeps_replaced", False)
        )
        for folder, files in listed["folders"]:
            for name, size, modified, *key in files:
                path = f"{folder}/{name}"
                if not was_backed_up_here(path):
                    snapshot.foreign_files += 1
                    continue
                snapshot.files[path] = Entry(size, modified, snapshot_id)
                if key:
                    snapshot.content_keys[path] = key[0]
        return snapshot

    def _read_snapshot(
        self, snapshot_id: str, report: Report, progress: Callable[[int], None]
    ) -> Snapshot | None:
        """Reads restic's own lists of folders and seals the result for next time."""
        self._repository.index_ids()
        folders: dict[str, list[tuple[str | int, ...]]] = {}
        videos: dict[str, tuple[str, ...]] = {}
        for node in self._repository.files_in(snapshot_id, progress):
            row = (name_of(node.path), node.size, node.modified)
            if node.part_ids and is_video(node.path):
                key = self._sealer.content_key(node.part_ids)
                videos[key] = tuple(node.part_ids)
                row = (*row, key)
            folders.setdefault(folder_of(node.path), []).append(row)
        if videos:
            report("Mapping the parts of the videos")
            wanted = (part for part_ids in videos.values() for part in part_ids)
            places = self._repository.places_of(wanted, progress)
            for key, part_ids in videos.items():
                part_map = self._repository.map_parts(part_ids, places)
                self._extras.write_map(key, part_map)
        about = self._repository.read_file("snapshots", snapshot_id)
        listed = {
            "time": about["time"],
            "original": about.get("original") or snapshot_id,
            "keeps_replaced": KEEPS_REPLACED_TAG in (about.get("tags") or ()),
            "folders": list(folders.items()),
        }
        data = json.dumps(listed, ensure_ascii=False).encode()
        self._extras.write(Kind.NAMES, snapshot_id, data)
        return self._load_snapshot(snapshot_id)

    def video_keys_by_snapshot(self) -> dict[str, set[str]]:
        return {
            snapshot_id: set(snapshot.content_keys.values())
            for snapshot_id, snapshot in self.snapshots.items()
        }

    def foreign_snapshots(self) -> list[str]:
        """Snapshots that hold nothing but files of other programs."""
        return [i for i, item in self.snapshots.items() if item.foreign_files and not item.files]

    def is_verified(self, path: str) -> bool:
        """The pieces of this copy were compared by hash, and nothing bad was found since."""
        entry = self.latest.get(path)
        if not entry or path in self._state.damaged_files:
            return False
        return self.snapshots[entry.snapshot].original in self._state.verified

    def old_versions(self) -> dict[str, set[str]]:
        """Those that may be deleted, by snapshot. The latest copy is in Drive and verified."""
        old: dict[str, set[str]] = {}
        for path in filter(self.is_verified, self.versions.paths):
            for version in self.versions.that_may_go(path):
                old.setdefault(version.snapshot, set()).add(path)
        return old

    # ---------------------------------------------------------------- where the files are here

    def is_unchanged(self, path: str, here: os.stat_result) -> bool:
        """Same size, and the same time or a content that was compared."""
        return here.st_size == self.latest[path].size and self._has_same_time(path, here)

    def _has_same_time(self, path: str, here: os.stat_result) -> bool:
        entry = self.latest[path]
        # Compared by the minute, since that is all some disks and copy programs keep.
        minute = time.strftime("%Y-%m-%dT%H:%M", time.localtime(here.st_mtime))
        return (
            minute == entry.modified[:16]
            or finder.is_same_time(entry.modified, here.st_mtime)
            or self._notes.compared_times.get(path) == int(here.st_mtime)
        )

    def small_copy(self, path: str) -> SmallCopy | None:
        """The smaller file that belongs here, if the latest copy in Drive is its original."""
        small, entry = self._state.smaller.get(path), self.latest.get(path)
        is_pair = small and entry and small.originals[-1] == (entry.size, entry.modified)
        return small if is_pair else None

    def holds_small_copy(self, path: str, on_read: Callable[[int], None] = lambda _: None) -> bool:
        """Reads the file here and compares its hash. False if it cannot be read."""
        small = self.small_copy(path)
        digest = hashlib.sha256()
        try:
            with open(to_windows(path), "rb") as file:
                while block := file.read(_BLOCK):
                    digest.update(block)
                    on_read(len(block))
        except OSError:
            return False
        return small is not None and digest.hexdigest() == small.sha256

    def compare(self, path: str, here: os.stat_result) -> FileState:
        """What a file that is here and in Drive is."""
        if self.is_unchanged(path, here):
            return FileState.BOTH
        small = self.small_copy(path)
        if small and here.st_size == small.size and self._has_same_time(path, here):
            return FileState.SMALLER
        return FileState.CHANGED

    def size_here(self, path: str) -> int:
        """How much room deleting it here frees."""
        small, record = self.small_copy(path), self.tree.record(path)
        if small and record and record.state == FileState.SMALLER:
            return small.size
        return self.latest[path].size

    def state_now(self, path: str) -> FileState:
        """Looks at the disk again, for decisions that must not rely on the last scan."""
        if not is_disk_connected(path):
            return FileState.UNKNOWN
        try:
            here = os.stat(to_windows(path))
        except OSError:
            was_unknown = self.tree.state(path) == FileState.UNKNOWN
            return FileState.UNKNOWN if was_unknown else FileState.CLOUD
        return self.compare(path, here)

    def scan_disks(self, report: Report, progress: Callable[[int], None]) -> None:
        """Lists every folder once instead of asking for every file."""
        report("Looking at the files on this computer", total=len(self.latest))
        by_folder: dict[str, list[str]] = {}
        for path in self.latest:
            by_folder.setdefault(folder_of(path), []).append(path)
        scan = _DiskScan(self)
        for paths in by_folder.values():
            scan.look_at(paths)
            progress(len(scan.records))
        files = scan.records
        for letter in self._note_serials(scan.disks_with_files):
            for path, record in files.items():
                if path[1] == letter:
                    files[path] = record._replace(state=FileState.UNKNOWN)
        for source in self._state.sources:
            if is_network_drive(source) and not os.path.exists(source):
                _mark_unreachable(files, as_folder(source))
            for file, path in self.files_in_source(source):
                if path not in files:
                    record = _record_of_new_file(file)
                    if record:
                        files[path] = record
        self.unclear_times = scan.unclear_times
        self.tree = FileTree(files, self.content_keys)
        self.is_loaded = True
        self.revision += 1

    def _note_serials(self, disks_with_files: Collection[str]) -> list[str]:
        """Remembers the disks and returns letters that belong to another disk now."""
        noted = self._state.disk_serials
        letters = {path[1] for path in self.latest}
        current = {letter: disk_serial(letter) for letter in letters}
        self._state.disk_serials = noted | {
            letter: serial
            for letter, serial in current.items()
            if letter in disks_with_files and serial is not None
        }
        return [
            letter
            for letter, serial in noted.items()
            if letter not in disks_with_files and current.get(letter) not in (None, serial)
        ]

    # ---------------------------------------------------------------- added folders

    def files_in_source(self, source: str) -> Iterator[tuple[str, str]]:
        """Windows and vault paths below an added folder, without what was taken off the list."""
        below = as_folder(source)
        excluded = [path for path in self._state.excluded if path.startswith(below)]
        files = {path for path in excluded if not path.endswith("/")}
        folders = tuple(path for path in excluded if path.endswith("/"))
        for file in files_below([source]):
            path = to_vault(file)
            if path not in files and not (folders and path.startswith(folders)):
                yield file, path

    def take_off_list(self, chosen: Iterable[str]) -> None:
        """Stops showing and watching these places. Nothing is deleted, here or in Drive."""
        chosen = list(chosen)
        sources = {source: to_vault(source) for source in self._state.sources}
        excluded = set(self._state.excluded)
        for path in chosen:
            folder = f"{path.rstrip('/')}/"
            sources = {
                source: place
                for source, place in sources.items()
                if place != path and not f"{place}/".startswith(folder)
            }
            excluded = {e for e in excluded if e != path and not e.startswith(folder)}
            if any(path.startswith(f"{place}/") for place in sources.values()):
                excluded.add(path)
        folders = tuple(path for path in chosen if path.endswith("/"))
        self._state.sources = tuple(sorted(sources))
        self._state.kept = {f: known for f, known in self._state.kept.items() if f in sources}
        self._state.excluded = tuple(sorted(excluded))
        self._state.unfinished = tuple(
            file
            for file in self._state.unfinished
            if to_vault(file) not in chosen
            and not (folders and f"{to_vault(file)}/".startswith(folders))
        )


def _mark_unreachable(files: dict[str, FileRecord], folder: str) -> None:
    """A share that does not answer is not an empty folder."""
    for path, record in files.items():
        if path.startswith(folder):
            files[path] = record._replace(state=FileState.UNKNOWN)


class _DiskScan:
    def __init__(self, catalog: Catalog) -> None:
        self._catalog = catalog
        self._connected: dict[str, bool] = {}
        self.records: dict[str, FileRecord] = {}
        self.disks_with_files: set[str] = set()
        self.unclear_times: dict[str, int] = {}

    def look_at(self, paths: list[str]) -> None:
        """Files that are all in the same folder."""
        letter = paths[0][1]
        if letter not in self._connected:
            self._connected[letter] = os.path.exists(disk_root(paths[0]))
        here = _list_files(folder_of(paths[0])) if self._connected[letter] else None
        for path in paths:
            entry = self._catalog.latest[path]
            state = self._compare(path, here)
            verified = self._catalog.is_verified(path)
            small = self._catalog.small_copy(path) if state == FileState.SMALLER else None
            self.records[path] = FileRecord(
                entry.size, entry.modified, state, verified, small.size if small else 0
            )

    def _compare(self, path: str, here: dict[str, os.DirEntry[str]] | None) -> FileState:
        if here is None:
            return FileState.UNKNOWN
        found = here.get(name_of(path).lower())
        try:
            stat = found.stat() if found else None
        except OSError:
            stat = None
        if not stat:
            return FileState.CLOUD
        self.disks_with_files.add(path[1])
        state = self._catalog.compare(path, stat)
        if state == FileState.CHANGED:
            small = self._catalog.small_copy(path)
            if stat.st_size in (self._catalog.latest[path].size, small and small.size):
                self.unclear_times[path] = int(stat.st_mtime)
        return state


def _list_files(folder: str) -> dict[str, os.DirEntry[str]]:
    try:
        with os.scandir(to_windows(folder)) as entries:
            return {entry.name.lower(): entry for entry in entries if entry.is_file()}
    except OSError:
        return {}


def _record_of_new_file(file: str) -> FileRecord | None:
    try:
        stat = os.stat(file)
    except OSError:
        return None
    modified = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(stat.st_mtime))
    return FileRecord(stat.st_size, modified, FileState.LOCAL, verified=False)


def count_and_size(catalog: Catalog, versions: dict[str, set[str]]) -> tuple[int, int]:
    """How many old copies these are and how much they hold."""
    counted = Counter[str]()
    for snapshot_id, paths in versions.items():
        counted["files"] += len(paths)
        counted["bytes"] += sum(catalog.snapshots[snapshot_id].files[p].size for p in paths)
    return counted["files"], counted["bytes"]
