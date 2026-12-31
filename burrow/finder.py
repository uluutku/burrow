"""Finds files that were moved or renamed on this computer, without reading them.

First by the number NTFS gives every file, which works inside one disk and needs no search, then by
looking through the disks for the same name, size and time. What is found is only a proposal: the
contents are compared before any record changes.
"""

import os
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass

from .paths import folder_of, name_of, to_vault

BUFFER_FOLDER_NAME = "Burrow-buffer"
# Where a smaller video grows before it is checked and copied next to the old one.
TEMPORARY_FOLDER_NAME = "Burrow-temporary"

_SKIPPED_FOLDERS = {
    *("windows", "windows.old", "$windows.~bt", "program files", "program files (x86)"),
    *("programdata", "appdata", "system volume information", "$recycle.bin", "recovery"),
    *("node_modules", ".git", BUFFER_FOLDER_NAME.lower(), TEMPORARY_FOLDER_NAME.lower()),
}
# So many files can have the same name and size (think of empty ones) that only some are compared.
_MOST_CANDIDATES = 200
_TIME_MATCH = 100


@dataclass(frozen=True)
class MovedGroup:
    """Files that moved together, which makes them one question."""

    old_folder: str
    new_folder: str
    # Old path in the vault and new path on this computer.
    files: tuple[tuple[str, str], ...]


def is_same_time(modified: str, timestamp: float) -> bool:
    """FAT and exFAT round to two seconds."""
    try:
        return abs(to_timestamp(modified) - timestamp) <= 2
    except (ValueError, OverflowError):
        return False


def to_timestamp(modified: str) -> float:
    return time.mktime(time.strptime(modified[:19], "%Y-%m-%dT%H:%M:%S"))


def shared_ending(first: str, second: str) -> int:
    """How many parts of two paths are the same, counted from the end."""
    count = 0
    pairs = zip(reversed(first.lower().split("/")), reversed(second.lower().split("/")))  # noqa: B905
    for a, b in pairs:
        if a != b:
            break
        count += 1
    return count


def walk(
    roots: Iterable[str], should_stop: Callable[[], bool], skipped: Collection[str] = ()
) -> Iterator[os.DirEntry[str]]:
    """Every file, those in upper folders first. No links and no system folders."""
    skipped = {os.path.normcase(os.path.abspath(path)) for path in skipped}
    level = list(roots)
    while level:
        next_level = []
        for folder in level:
            if should_stop():
                return
            for entry in _scan(folder):
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if not entry.is_junction() and not _is_skipped(entry, skipped):
                            next_level.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        yield entry
                except OSError:
                    continue
        level = next_level


def _scan(folder: str) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(folder) as entries:
            return list(entries)
    except OSError:
        return []


def _is_skipped(entry: os.DirEntry[str], skipped: Collection[str]) -> bool:
    return entry.name.lower() in _SKIPPED_FOLDERS or os.path.normcase(entry.path) in skipped


class Search:
    """Looks for files by what the vault knows about them: {path: (size, time)}."""

    def __init__(self, lost: Mapping[str, tuple[int, str]]) -> None:
        self._lost = dict(lost)
        self.found: dict[str, str] = {}

    def check_known_places(self, places: Mapping[str, str]) -> None:
        """Places that Windows itself gave for a file."""
        for path, file in places.items():
            try:
                here = os.stat(file)
            except OSError:
                continue
            size, modified = self._lost[path]
            if here.st_size == size and is_same_time(modified, here.st_mtime):
                self.found[path] = file

    def look_through(
        self,
        roots: Iterable[str],
        should_stop: Callable[[], bool],
        *,
        skipped: Collection[str] = (),
        size_is_enough: bool = False,
    ) -> None:
        """Same name and size, and also the same time or the same folder name.

        When the user pointed at the folder, name and size are enough.
        """
        wanted: dict[tuple[str, int], list[str]] = {}
        for path, (size, _) in self._lost.items():
            if path not in self.found:
                wanted.setdefault((name_of(path).lower(), size), []).append(path)
        names = {name for name, _ in wanted}
        open_paths = {path for paths in wanted.values() for path in paths}
        candidates: list[tuple[int, str, str]] = []
        for entry in walk(roots, should_stop, skipped) if wanted else ():
            name = entry.name.lower()
            if name not in names:
                continue
            try:
                here = entry.stat()
            except OSError:
                continue
            place = to_vault(entry.path)
            for path in wanted.get((name, here.st_size), ())[:_MOST_CANDIDATES]:
                same_time = is_same_time(self._lost[path][1], here.st_mtime)
                ending = shared_ending(path, place)
                is_likely = same_time or (here.st_size and (size_is_enough or ending > 1))
                if path != place and is_likely:
                    candidates.append((-ending - _TIME_MATCH * same_time, path, entry.path))
                    if same_time and ending > 1:
                        open_paths.discard(path)
            if not open_paths:
                break  # There is a good place for every file.
        self._take_best(candidates)

    def _take_best(self, candidates: list[tuple[int, str, str]]) -> None:
        """The best match first, and every file here is used once."""
        used = set(self.found.values())
        for _, path, file in sorted(candidates):
            if path not in self.found and file not in used:
                self.found[path] = file
                used.add(file)


def group_moves(found: Mapping[str, str]) -> list[MovedGroup]:
    groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
    is_renamed: dict[tuple[str, str], bool] = {}
    for old, file in sorted(found.items()):
        new = to_vault(file)
        same = shared_ending(old, new)
        if same:
            folders = "/".join(old.split("/")[:-same]), "/".join(new.split("/")[:-same])
        else:
            folders = folder_of(old), folder_of(new)
        groups.setdefault(folders, []).append((old, file))
        is_renamed[folders] = is_renamed.get(folders, False) or not same
    moved = []
    for (old_folder, new_folder), files in groups.items():
        if not is_renamed[old_folder, new_folder]:
            # Name the deepest folder that holds all of them.
            below = [old[len(old_folder) :].split("/")[1:-1] for old, _ in files]
            shared = os.path.commonprefix(below)  # noqa: RUF071 - of lists
            old_folder = "/".join([old_folder, *shared])
            new_folder = "/".join([new_folder, *shared])
        moved.append(MovedGroup(old_folder or "/", new_folder or "/", tuple(files)))
    return sorted(moved, key=lambda group: -len(group.files))
