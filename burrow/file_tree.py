"""All known files as folders with sums, so that a million of them need not travel to the page."""

from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, NamedTuple

from .paths import folder_of, name_of

_ROOT = "/"
_SMALLEST_DUPLICATE = 10**6


class FileState(StrEnum):
    BOTH = "both"  # Here and in Drive, unchanged.
    SMALLER = "smaller"  # The video here was made smaller; its original is in Drive.
    CLOUD = "cloud"  # Only in Drive.
    LOCAL = "local"  # Only here, not uploaded yet.
    CHANGED = "changed"  # The file here is not the one in Drive.
    UNKNOWN = "unknown"  # In Drive; its disk is not connected.


# What the page can filter by. "other" is every state without a filter of its own.
OTHER = "other"
_FILTERS = (FileState.BOTH, FileState.CLOUD)

# What the user has here is safe in Drive.
SAVED_HERE = (FileState.BOTH, FileState.SMALLER)
HERE_AND_IN_CLOUD = (*SAVED_HERE, FileState.CHANGED)
ONLY_IN_CLOUD = (FileState.CLOUD, FileState.UNKNOWN)
IN_CLOUD = (*HERE_AND_IN_CLOUD, *ONLY_IN_CLOUD)


class FileRecord(NamedTuple):
    size: int
    modified: str
    state: FileState
    verified: bool
    # Of a video that was made smaller here. The other size is the one in Drive.
    size_here: int = 0


@dataclass(slots=True)
class Total:
    size: int = 0
    count: int = 0
    unverified: int = 0

    def add(self, other: "Total") -> None:
        self.size += other.size
        self.count += other.count
        self.unverified += other.unverified

    def to_json(self) -> dict[str, int]:
        return {"size": self.size, "count": self.count}


type Totals = dict[FileState, Total]


def _matches(state: FileState, state_filter: str) -> bool:
    return not state_filter or _filter_of(state) == state_filter


def _filter_of(state: FileState) -> str:
    if state in SAVED_HERE:
        return FileState.BOTH
    return state if state in _FILTERS else OTHER


class FileTree:
    MOST_FILES_LISTED = 1000

    def __init__(
        self, files: dict[str, FileRecord], content_keys: Mapping[str, str] | None = None
    ) -> None:
        self.files = files
        self.duplicate_bytes = _count_duplicates(files, content_keys or {})
        self._files_in: dict[str, list[str]] = {}
        self._folders_in: dict[str, set[str]] = {}
        self._totals: dict[str, Totals] = {_ROOT: {}}
        direct: dict[str, Totals] = {}
        for path, record in files.items():
            folder = f"{folder_of(path)}/"
            self._files_in.setdefault(folder, []).append(path)
            is_unverified = _filter_of(record.state) != OTHER and not record.verified
            _add(direct, folder, record.state, Total(record.size, 1, int(is_unverified)))
        for folder, totals in direct.items():
            for state, total in totals.items():
                _add(self._totals, folder, state, total)
                for child, parent in _parents(folder):
                    self._folders_in.setdefault(parent, set()).add(child)
                    _add(self._totals, parent, state, total)

    def record(self, path: str) -> FileRecord | None:
        return self.files.get(path)

    def state(self, path: str) -> FileState | None:
        record = self.files.get(path)
        return record.state if record else None

    def count(self, folder: str, *states: FileState) -> int:
        """Files below a folder in one of these states. The folder ends with a slash."""
        totals = self._totals.get(folder, {})
        return sum(totals[state].count for state in states if state in totals)

    def count_waiting(self, folder: str) -> int:
        """Files below a folder that are new or changed."""
        return self.count(folder, FileState.LOCAL, FileState.CHANGED)

    def list_folder(self, folder: str, state_filter: str, search: str) -> dict[str, Any]:
        search = search.lower().strip()
        if search:
            found = [p for p in self.files if p.startswith(folder) and search in p.lower()]
        else:
            found = self._files_in.get(folder, [])
        paths = sorted(
            (p for p in found if _matches(self.files[p].state, state_filter)), key=str.lower
        )
        return {
            "totals": self._summarize(),
            "duplicate_bytes": self.duplicate_bytes,
            "unverified": sum(total.unverified for total in self._totals[_ROOT].values()),
            "folders": [] if search else list(self._list_subfolders(folder, state_filter)),
            "files": [self._describe_file(p) for p in paths[: self.MOST_FILES_LISTED]],
            "files_not_shown": max(0, len(paths) - self.MOST_FILES_LISTED),
            "is_empty": not self.files,
        }

    def _summarize(self) -> dict[str, dict[str, int]]:
        in_cloud = Total()
        by_filter = {name: Total() for name in (*_FILTERS, OTHER)}
        for state, total in self._totals[_ROOT].items():
            by_filter[_filter_of(state)].add(total)
            if state != FileState.LOCAL:
                in_cloud.add(total)
        in_cloud.size -= self.duplicate_bytes
        totals = {"in_cloud": in_cloud, **by_filter}
        return {str(name): total.to_json() for name, total in totals.items()}

    def _list_subfolders(self, folder: str, state_filter: str) -> Iterator[dict[str, Any]]:
        for path in self._folders_in.get(folder, ()):
            totals = {s: t for s, t in self._totals[path].items() if _matches(s, state_filter)}
            if totals:
                yield {
                    "path": path,
                    "name": path[len(folder) : -1],
                    "size": sum(total.size for total in totals.values()),
                    "count": sum(total.count for total in totals.values()),
                    "states": sorted(totals),
                    "verified": not any(total.unverified for total in totals.values()),
                }

    def _describe_file(self, path: str) -> dict[str, Any]:
        return {"path": path, **self.files[path]._asdict()}

    def select(
        self, chosen: Collection[str], state_filter: str = "", states: Collection[FileState] = ()
    ) -> list[str]:
        """Files among the chosen paths. A path that ends with a slash is a whole folder."""
        single = {path for path in chosen if path in self.files}
        folders = tuple(path for path in chosen if path.endswith("/"))
        return [
            path
            for path, record in self.files.items()
            if (path in single or (folders and path.startswith(folders)))
            and _matches(record.state, state_filter)
            and (not states or record.state in states)
        ]

    def summarize_selection(
        self, chosen: Collection[str], state_filter: str = ""
    ) -> dict[str, dict[str, int]]:
        totals: Totals = {}
        for path in self.select(chosen, state_filter):
            record = self.files[path]
            totals.setdefault(record.state, Total()).add(Total(record.size, 1))
        return {str(state): total.to_json() for state, total in totals.items()}


def _add(totals: dict[str, Totals], folder: str, state: FileState, total: Total) -> None:
    totals.setdefault(folder, {}).setdefault(state, Total()).add(total)


def _parents(folder: str) -> Iterator[tuple[str, str]]:
    """("/D/a/", "/D/") and then ("/D/", "/")."""
    while folder != _ROOT:
        parent = folder[: folder.rfind("/", 0, len(folder) - 1) + 1]
        yield folder, parent
        folder = parent


def _count_duplicates(files: Mapping[str, FileRecord], content_keys: Mapping[str, str]) -> int:
    """The same content in two places lies in Drive only once."""
    seen: set[object] = set()
    duplicates = 0
    for path, record in files.items():
        if record.size <= _SMALLEST_DUPLICATE or record.state == FileState.LOCAL:
            continue
        identity = content_keys.get(path) or (
            record.size,
            record.modified,
            name_of(path).lower(),
        )
        if identity in seen:
            duplicates += record.size
        seen.add(identity)
    return duplicates
