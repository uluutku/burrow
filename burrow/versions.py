"""How long earlier versions of files stay in Drive.

A backup that runs by itself cannot know that a file was damaged, or locked by somebody who wants
money for it. So what it replaces stays for a while. Its snapshots carry a tag in Drive, from which
every computer can tell these versions apart from the current ones.
"""

import time
from collections.abc import Iterator, Mapping, Set
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .finder import to_timestamp

if TYPE_CHECKING:
    from .catalog import Snapshot
    from .vault.state import VaultState

_DAY = 24 * 3600
KEPT_FOR = 30 * _DAY
# If more time than this seems to have passed at once, the clock jumped or the vault was locked for
# weeks. That counts as one day, so there is still time to notice that a file is damaged.
_LONGEST_STEP = 7 * _DAY


@dataclass(frozen=True)
class Version:
    """A copy of a file in Drive that a newer one has replaced."""

    snapshot: str
    size: int
    modified: str
    # When that happened, by the clock of the computer.
    replaced: float
    # What the snapshot that replaced it was first called, if the version has to stay for a while.
    replaced_by: str = ""
    # The original of a video that was made smaller here. It stays until the user deletes the file.
    is_original: bool = False


class EarlierVersions:
    """Time is counted twice: by the clock, and by ``state.time_seen``, which cannot jump."""

    def __init__(self, state: "VaultState") -> None:
        self._state = state
        # The oldest version of a file comes first.
        self._versions: dict[str, list[Version]] = {}
        self._keeping: set[str] = set()
        self.bytes = 0

    def use(self, snapshots: Mapping[str, "Snapshot"]) -> None:
        """The snapshots have to be in the order in which they were made."""
        versions: dict[str, list[Version]] = {}
        newer: dict[str, tuple[Snapshot, tuple[int, str]]] = {}
        for snapshot_id, snapshot in reversed(list(snapshots.items())):
            for path, (size, modified, _) in snapshot.files.items():
                file = size, modified
                successor, file_there = newer.get(path, (None, None))
                newer[path] = snapshot, file
                if not successor:
                    continue
                # A file that only went up once more did not become another one.
                is_different, small = file != file_there, self._state.smaller.get(path)
                keeps = is_different and successor.keeps_replaced
                version = Version(
                    *(snapshot_id, size, modified, to_timestamp(successor.time)),
                    replaced_by=successor.original if keeps else "",
                    is_original=is_different and small is not None and file in small.originals,
                )
                versions.setdefault(path, []).insert(0, version)
        self._versions = versions
        self._keeping = {s.original for s in snapshots.values() if s.keeps_replaced}
        self.bytes = sum(version.size for of_file in versions.values() for version in of_file)

    def note_time(self) -> None:
        """To be called now and then, so that the time that passes counts."""
        state, now = self._state, time.time()
        step = now - state.time_noted if state.time_noted else 0
        state.time_seen += max(step, 0) if step <= _LONGEST_STEP else _DAY
        state.time_noted = now
        state.replaced_at = {
            snapshot: state.replaced_at.get(snapshot, state.time_seen) for snapshot in self._keeping
        }

    @property
    def paths(self) -> Set[str]:
        return self._versions.keys()

    def of(self, path: str) -> list[Version]:
        return self._versions.get(path, [])

    def stay_until(self, version: Version) -> float:
        """0 if it may go now."""
        if not version.replaced_by:
            return 0
        state, now = self._state, time.time()
        begin = state.replaced_at.get(version.replaced_by, state.time_seen)
        until = now + begin + KEPT_FOR - state.time_seen
        if version.replaced <= now:  # Otherwise the clock was wrong then, or is now.
            until = max(until, version.replaced + KEPT_FOR)
        return until if until > now else 0

    def that_may_go(self, path: str) -> Iterator[Version]:
        """Versions go in the order in which they came: if one still has to stay, so do those after
        it. A version that has lost its successor would no longer know why it is there."""
        for version in self.of(path):
            if version.is_original:
                continue
            if self.stay_until(version):
                return
            yield version

    def has_to_stay(self, path: str) -> bool:
        return any(v.is_original or self.stay_until(v) for v in self.of(path))

    def describe(self, path: str) -> list[dict[str, Any]]:
        """For the page, the latest one first."""
        return [
            {
                "snapshot": version.snapshot,
                "size": version.size,
                "modified": version.modified[:19],
                "replaced": _to_text(version.replaced),
                "until": _to_text(until) if (until := self.stay_until(version)) else "",
                "is_original": version.is_original,
            }
            for version in reversed(self.of(path))
        ]


def _to_text(moment: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(moment))
