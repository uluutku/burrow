"""Bringing files back from Drive."""

import json
import os
import shutil
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import ClassVar

from ..messages import BurrowError, Message, message
from ..paths import as_pattern, folder_of, name_of, smallest_cover, to_windows
from ..worker import Job, Work
from .refresh import scan_disks

KEPT_FREE = 500 * 10**6


@dataclass(frozen=True)
class Restore(Job):
    name: ClassVar[str] = "restore"
    paths: tuple[str, ...] = ()
    # A folder for all of them, or empty for the places they came from.
    target: str = ""

    def run(self, work: Work) -> Message:
        latest = work.vault.catalog.latest
        paths = [path for path in self.paths if path in latest]
        self._require_room(work, paths)
        total = sum(latest[path].size for path in paths)
        work.step("Downloading", total=total, unit="bytes")
        done = 0
        for snapshot, folder, chosen in self._plan(work, paths):
            done += self._restore_folder(work, snapshot, folder, chosen, done, total)
        there = [p for p in paths if _size_of(self._place_of(p)) == latest[p].size]
        scan_disks(work)
        if len(there) < len(paths):
            complete = set(there)
            missing = next(path for path in paths if path not in complete)
            raise BurrowError(
                "{count:file|files} downloaded, {missing:file|files} not"
                " (another file may be in the way): {name}",
                count=len(there),
                missing=len(paths) - len(there),
                name=name_of(missing),
            )
        return message(
            "{count:file|files} downloaded, and their contents verified.", count=len(there)
        )

    def _place_of(self, path: str) -> str:
        if not self.target:
            return to_windows(path)
        return os.path.join(self.target, path[1:].replace("/", "\\"))

    def _require_room(self, work: Work, paths: Sequence[str]) -> None:
        needed: dict[str, int] = {}
        for path in paths:
            place = self._place_of(path)
            if not os.path.exists(place):
                size = work.vault.catalog.latest[path].size
                needed[place[:3]] = needed.get(place[:3], 0) + size
        for disk, size in needed.items():
            require_room_on_disk(disk, size)

    @staticmethod
    def _plan(work: Work, paths: Sequence[str]) -> Iterator[tuple[str, str, list[str]]]:
        """(snapshot, folder, what to take out of it), with as few runs of restic as possible."""
        by_snapshot: dict[str, list[str]] = {}
        for path in paths:
            by_snapshot.setdefault(work.vault.catalog.latest[path].snapshot, []).append(path)
        for snapshot, chosen in by_snapshot.items():
            by_folder: dict[str, list[str]] = {}
            everything = work.vault.catalog.snapshots[snapshot].files
            for path in smallest_cover(chosen, everything, for_restore=True):
                by_folder.setdefault(folder_of(path), []).append(path)
            for folder, items in by_folder.items():
                yield snapshot, folder, items

    def _restore_folder(
        self, work: Work, snapshot: str, folder: str, chosen: list[str], done: int, total: int
    ) -> int:
        target = self._place_of(folder)
        os.makedirs(target, exist_ok=True)
        restored = 0

        def read_line(line: bytes) -> None:
            nonlocal restored
            try:
                said = json.loads(line)
            except ValueError:
                return
            if "bytes_restored" in said or "bytes_skipped" in said:
                restored = said.get("bytes_restored", 0) + said.get("bytes_skipped", 0)
                work.progress(min(total, done + restored))

        patterns = [f"/{as_pattern(name_of(path))}" for path in chosen]
        with work.engine.pattern_arguments("--include", patterns) as arguments:
            result = work.engine.follow(
                *("restore", f"{snapshot}:{folder}", "--target", target),
                *("--overwrite", "never", "--verify", "--json", *arguments),
                on_line=read_line,
            )
        work.check_cancelled()
        if not result.ok:
            raise BurrowError("The download failed: {detail}", detail=result.summary)
        return restored


def require_room_on_disk(place: str, needed: int) -> None:
    free = shutil.disk_usage(place).free
    if needed and needed > free - KEPT_FREE:
        raise BurrowError(
            "Drive {disk} has too little room: {needed:size} needed, {free:size} free."
            " Nothing was downloaded.",
            disk=place[:2],
            needed=needed,
            free=free,
        )


def _size_of(file: str) -> int:
    try:
        return os.path.getsize(file)
    except OSError:
        return -1
