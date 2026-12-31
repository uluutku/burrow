"""Small sealed notes about files on this computer, so that the user is not asked twice."""

import json
import threading
import time
from collections.abc import Iterable

from .vault.extras import Extras, Kind

_FILE = "notes"
_SEARCH_AGAIN_AFTER = 7 * 24 * 3600


class Notes:
    """Values are replaced and never changed in place, so other threads can read at any time."""

    def __init__(self, extras: Extras) -> None:
        self._extras = extras
        self._lock = threading.RLock()
        try:
            noted = json.loads(extras.read(Kind.NOTES, _FILE) or b"{}")
        except ValueError:
            noted = {}
        # Removed here on purpose, or not worth asking about again: no search for these.
        self.removed: frozenset[str] = frozenset(noted.get("removed", ()))
        # Taken out of Drive on purpose: the file here is not offered as a new one.
        self.declined: frozenset[str] = frozenset(noted.get("declined", ()))
        # Files whose content was compared after only their time had changed.
        self.compared_times: dict[str, int] = noted.get("compared_times", {})
        # Videos that did not get smaller although it was tried, with the size they had.
        self.incompressible: dict[str, int] = noted.get("incompressible", {})
        # What the last search did not find, on which disks, and when that was.
        self._not_found: frozenset[str] = frozenset(noted.get("not_found", ()))
        self._searched_disks: frozenset[int] = frozenset(noted.get("searched_disks", ()))
        self._searched_at: float = noted.get("searched_at", 0.0)

    def _save(self) -> None:
        noted = {
            "removed": sorted(self.removed),
            "declined": sorted(self.declined),
            "compared_times": self.compared_times,
            "incompressible": self.incompressible,
            "not_found": sorted(self._not_found),
            "searched_disks": sorted(self._searched_disks),
            "searched_at": self._searched_at,
        }
        self._extras.write(Kind.NOTES, _FILE, json.dumps(noted, ensure_ascii=False).encode())

    def add_removed(self, paths: Iterable[str]) -> None:
        with self._lock:
            self.removed |= set(paths)
            self._save()

    def add_declined(self, paths: Iterable[str]) -> None:
        with self._lock:
            self.declined |= set(paths)
            self._save()

    def add_compared_times(self, times: dict[str, int]) -> None:
        with self._lock:
            self.compared_times = self.compared_times | times
            self._save()

    def add_incompressible(self, file: str, size: int) -> None:
        with self._lock:
            self.incompressible = self.incompressible | {file: size}
            self._save()

    @property
    def not_found(self) -> frozenset[str]:
        return self._not_found

    def drop_outdated(
        self, *, removed: Iterable[str], declined: Iterable[str], not_found: Iterable[str]
    ) -> None:
        removed, declined, not_found = set(removed), set(declined), set(not_found)
        if not removed and not declined and not not_found:
            return
        with self._lock:
            self.removed -= removed
            self.declined -= declined
            self._not_found -= not_found
            self._save()

    def recently_not_found(self, disks: Iterable[int]) -> frozenset[str]:
        """Files that a complete search of these disks did not find within the last week."""
        is_recent = time.time() - self._searched_at < _SEARCH_AGAIN_AFTER
        return self._not_found if is_recent and self._searched_disks >= set(disks) else frozenset()

    def note_search(self, not_found: Iterable[str], disks: Iterable[int]) -> None:
        with self._lock:
            if not self.recently_not_found(disks):
                self._searched_at = time.time()
            self._not_found = frozenset(not_found)
            self._searched_disks = frozenset(disks)
            self._save()
