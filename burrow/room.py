"""Finds what could make room on a disk, ordered from what costs nothing to what costs the most.

Nothing is changed here, and nothing but the headers of videos is read.
"""

import os
import re
import secrets
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from .file_tree import SAVED_HERE, FileState
from .finder import BUFFER_FOLDER_NAME, TEMPORARY_FOLDER_NAME
from .jobs.remove import RemoveHere
from .jobs.upload import Upload
from .paths import IGNORED_NAMES, UNFINISHED, is_video, to_vault, to_windows
from .program_files import find_program_files
from .shrink_plan import Fingerprint, is_really_here, plan_shrinking

if TYPE_CHECKING:
    from .open_vault import OpenVault

_SMALLEST_FOLDER = 10**9
_SMALLEST_VIDEO = 50 * 10**6
_SMALLEST_ITEM = 10**6
_MOST_ITEMS_OF_A_KIND = 60
# A folder that has hardly anything of its own is not offered; the folders in it are.
_SMALL_REST = 0.1

_USER_FOLDER = re.compile(r".:\\Users(\\[^\\]+)?", re.IGNORECASE)
# These belong to programs, which would no longer run without them.
_OF_PROGRAMS = {
    *("windows", "windows.old", "$windows.~bt", "program files", "program files (x86)"),
    *("programdata", "appdata", "system volume information", "$recycle.bin", "recovery"),
    *("steamapps", "riot games", "epic games", "xboxgames", "gog galaxy", "windowsapps"),
    *(".git", "node_modules", ".venv", "venv", "site-packages", "miniconda3", "anaconda3"),
    *(".cache", ".ollama", ".lmstudio", ".nuget", ".gradle", ".cargo", ".rustup", "docker"),
    *(BUFFER_FOLDER_NAME.lower(), TEMPORARY_FOLDER_NAME.lower()),
}


class RoomKind(StrEnum):
    """In the order in which they are offered."""

    IN_DRIVE = "in-drive"
    VIDEOS = "videos"
    FOLDERS = "folders"
    # Only shown. Burrow never deletes these.
    PROGRAMS = "programs"


@dataclass(frozen=True)
class RoomItem:
    kind: RoomKind
    folder: str
    # What it frees.
    size: int
    # Windows paths.
    files: tuple[str, ...] = ()
    videos: Mapping[str, Fingerprint] = field(default_factory=dict)
    name: str = ""
    id: str = field(default_factory=lambda: secrets.token_hex(4))

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "id": self.id,
            "folder": self.folder,
            "size": self.size,
            "count": len(self.files) or len(self.videos),
            "name": self.name,
        }


class RoomSearch:
    """Looks through one disk in the background."""

    def __init__(self, vault: "OpenVault", letter: str) -> None:
        self.letter = letter
        self.items: list[RoomItem] = []
        self.files_seen = 0
        self.is_done = False
        self._vault = vault
        self._is_stopped = False
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self) -> None:
        self._is_stopped = True

    def _should_stop(self) -> bool:
        return self._is_stopped or self._vault.is_closed

    def to_json(self) -> dict[str, Any]:
        return {
            "letter": self.letter,
            "is_done": self.is_done,
            "files_seen": self.files_seen,
            "items": [item.to_json() for item in self.items] if self.is_done else [],
        }

    def chosen(self, ids: Iterable[str]) -> list[RoomItem]:
        ids = set(ids)
        return [item for item in self.items if item.id in ids]

    def _run(self) -> None:
        try:
            for find in (self._find_in_drive, self._find_on_disk, self._find_of_programs):
                items = [item for item in find() if item.size >= _SMALLEST_ITEM]
                for kind in RoomKind:
                    of_kind = [item for item in items if item.kind == kind]
                    of_kind.sort(key=lambda item: -item.size)
                    self.items += of_kind[:_MOST_ITEMS_OF_A_KIND]
        except Exception as error:  # noqa: BLE001 - what was found so far is still right
            self._vault.note(f"room: {type(error).__name__} {str(error)[:80]}")
        finally:
            self.is_done = True

    def _find_in_drive(self) -> Iterator[RoomItem]:
        by_folder: dict[str, list[str]] = {}
        sizes: dict[str, int] = {}
        for path, record in self._vault.catalog.tree.files.items():
            if path[1] == self.letter and record.state in SAVED_HERE and record.verified:
                file = to_windows(path)
                folder = os.path.dirname(file)
                by_folder.setdefault(folder, []).append(file)
                sizes[folder] = sizes.get(folder, 0) + (record.size_here or record.size)
        for folder, files in by_folder.items():
            yield RoomItem(RoomKind.IN_DRIVE, folder, sizes[folder], tuple(files))

    def _find_on_disk(self) -> Iterator[RoomItem]:
        disk = self._look_through_disk()
        yield from self._find_videos(disk.videos)
        for folder, size in disk.large_folders():
            files = tuple(disk.files_below(folder))
            yield RoomItem(RoomKind.FOLDERS, folder, size, files)

    def _look_through_disk(self) -> "DiskContent":
        tree = self._vault.catalog.tree
        skipped = {self._vault.folder, self._vault.buffer_folder}

        def state_of(file: str) -> FileState | None:
            return tree.state(to_vault(file))

        disk = DiskContent(f"{self.letter}:\\", state_of, skipped)
        for _ in disk.walk():
            self.files_seen = disk.files_seen
            if self._should_stop():
                break
        return disk

    def _find_videos(self, files: Iterable[str]) -> Iterator[RoomItem]:
        vault = self._vault
        plan = plan_shrinking(
            files, vault.encoder, vault.notes.incompressible, should_stop=self._should_stop
        )
        by_folder: dict[str, dict[str, Fingerprint]] = {}
        for file, seen in plan.videos.items():
            by_folder.setdefault(os.path.dirname(file), {})[file] = seen
        for folder, videos in by_folder.items():
            saved = sum(size - plan.expected[file] for file, (size, _) in videos.items())
            yield RoomItem(RoomKind.VIDEOS, folder, saved, videos=videos)

    def _find_of_programs(self) -> Iterator[RoomItem]:
        for kind, folder, size in find_program_files(self.letter, self._should_stop):
            yield RoomItem(RoomKind.PROGRAMS, folder, size, name=kind)


class DiskContent:
    """What lies on a disk besides the files of programs and what is in Drive already."""

    def __init__(
        self,
        root: str,
        state_of: Callable[[str], FileState | None],
        skipped: Iterable[str] = (),
    ) -> None:
        self.files_seen = 0
        self.videos: list[str] = []
        self._root = root
        self._state_of = state_of
        self._skipped = {os.path.normcase(folder) for folder in skipped}
        self._files: dict[str, list[str]] = {}
        self._sizes: dict[str, int] = {}
        self._children: dict[str, list[str]] = {}
        # Folders that must not leave as a whole, because of something in them.
        self._staying: set[str] = set()

    def walk(self) -> Iterator[None]:
        """Yields after every folder. The parents come before their children."""
        waiting = [self._root]
        while waiting:
            folder = waiting.pop()
            waiting += self._look_at(folder)
            yield

    def _look_at(self, folder: str) -> list[str]:
        """Notes the files of a folder and returns the folders in it."""
        try:
            with os.scandir(folder) as found:
                entries = list(found)
        except OSError:
            self._keep(folder)
            return []
        names = {entry.name.lower() for entry in entries}
        is_of_program = not _OF_PROGRAMS.isdisjoint(names) or any(
            name.endswith(".dll") for name in names
        )
        if is_of_program:
            self._keep(folder)
            if not self._is_only_a_place(folder):
                return []
        folders = []
        for entry in entries:
            try:
                if not is_really_here(entry.stat(follow_symlinks=False)):
                    self._keep(folder)
                elif entry.is_dir():
                    if entry.name.lower() not in _OF_PROGRAMS:
                        folders.append(entry.path)
                else:
                    self._note_file(folder, entry)
            except OSError:
                self._keep(folder)
        folders = [path for path in folders if os.path.normcase(path) not in self._skipped]
        self._children[folder] = folders
        return folders

    def _note_file(self, folder: str, entry: os.DirEntry[str]) -> None:
        self.files_seen += 1
        if entry.name in IGNORED_NAMES or entry.name.endswith(UNFINISHED):
            return
        state = self._state_of(entry.path)
        if state in SAVED_HERE:
            return
        if state == FileState.CHANGED:  # Which version is the right one is for the user to say.
            self._keep(folder)
            return
        size = entry.stat().st_size
        self._files.setdefault(folder, []).append(entry.path)
        self._sizes[folder] = self._sizes.get(folder, 0) + size
        if is_video(entry.name) and size >= _SMALLEST_VIDEO:
            self.videos.append(entry.path)

    def _is_only_a_place(self, folder: str) -> bool:
        """The disk itself and the folders of its users. They hold everything else."""
        return folder == self._root or _USER_FOLDER.fullmatch(folder) is not None

    def _keep(self, folder: str) -> None:
        while folder not in self._staying:
            self._staying.add(folder)
            folder = os.path.dirname(folder)

    def large_folders(self) -> Iterator[tuple[str, int]]:
        """Folders that can go as a whole, with their sizes. None of them lies in another one."""
        totals = dict(self._sizes)
        for folder in reversed(self._children):
            for child in self._children[folder]:
                totals[folder] = totals.get(folder, 0) + totals.get(child, 0)
        waiting = [self._root]
        while waiting:
            folder = waiting.pop()
            size = totals.get(folder, 0)
            large = [
                child
                for child in self._children.get(folder, ())
                if totals.get(child, 0) >= _SMALLEST_FOLDER
            ]
            rest = size - sum(totals[child] for child in large)
            must_stay = folder in self._staying or self._is_only_a_place(folder)
            if must_stay or (large and rest < _SMALL_REST * size):
                waiting += large
            else:
                yield folder, size

    def files_below(self, folder: str) -> Iterator[str]:
        waiting = [folder]
        while waiting:
            folder = waiting.pop()
            yield from self._files.get(folder, ())
            waiting += self._children.get(folder, ())


def make_room(vault: "OpenVault", items: Iterable[RoomItem], *, delete_oversized: bool) -> None:
    """Hands the chosen items to the jobs, which make their own proofs before anything goes.

    A folder is only emptied of the files that were there during the search, and only of those that
    the upload brought to Drive.
    """
    chosen = list(items)

    def files_of(kind: RoomKind) -> tuple[str, ...]:
        return tuple(to_vault(file) for item in chosen if item.kind == kind for file in item.files)

    in_drive, in_folders = files_of(RoomKind.IN_DRIVE), files_of(RoomKind.FOLDERS)
    folders = tuple(item.folder for item in chosen if item.kind == RoomKind.FOLDERS)
    if in_drive:
        vault.worker.add(RemoveHere(in_drive, delete_oversized))
    videos = {file: seen for item in chosen for file, seen in item.videos.items()}
    vault.make_smaller(videos, then_upload=folders)
    if folders:
        vault.worker.add(Upload(folders))
        vault.worker.add(RemoveHere(in_folders, delete_oversized))
