"""Bringing files back from Drive."""

import itertools
import json
import os
import shutil
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import ClassVar

from ..files import remove_if_there, size_of
from ..finder import to_timestamp
from ..messages import BurrowError, Message, message
from ..paths import UNFINISHED, as_pattern, folder_of, name_of, smallest_cover, to_windows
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
        there = [p for p in paths if size_of(self._place_of(p)) == latest[p].size]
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


@dataclass(frozen=True)
class RestoreVersion(Job):
    """Brings back an earlier version of a file, under a name of its own."""

    name: ClassVar[str] = "restore"
    path: str = ""
    snapshot: str = ""
    # A folder, or empty for the one of the file.
    target: str = ""

    def run(self, work: Work) -> Message:
        versions = work.vault.catalog.versions.of(self.path)
        version = next((v for v in versions if v.snapshot == self.snapshot), None)
        if not version:
            raise BurrowError("The list of versions has changed meanwhile. Open it again.")
        folder = self.target or to_windows(folder_of(self.path))
        os.makedirs(folder, exist_ok=True)
        require_room_on_disk(folder, version.size)
        moment = to_timestamp(version.modified)
        file = _free_name(folder, name_of(self.path), moment)
        copy = f"{file}{UNFINISHED}"
        work.step("Downloading", total=version.size, unit="bytes")
        try:
            with _growing_file(work, copy):
                # restic compares the hash of every part before it writes it.
                result = work.engine.follow("dump", "--target", copy, self.snapshot, self.path)
            work.check_cancelled()
            if not result.ok or size_of(copy) != version.size:
                raise BurrowError("The download failed: {detail}", detail=result.summary)
            os.utime(copy, (moment, moment))
            os.rename(copy, file)  # Fails if there is such a file by now.
        finally:
            remove_if_there(copy)
        scan_disks(work)
        return message(
            "The earlier version was downloaded as {name}. The file you have now was not touched.",
            name=os.path.basename(file),
        )


def _free_name(folder: str, name: str, moment: float) -> str:
    """ "letter (2026-03-01 14.05).docx", with a number if that is taken."""
    stem, extension = os.path.splitext(name)
    stem = f"{stem} ({time.strftime('%Y-%m-%d %H.%M', time.localtime(moment))})"
    numbers = itertools.chain([""], (f" {number}" for number in itertools.count(2)))
    return next(
        file
        for number in numbers
        if not os.path.exists(file := os.path.join(folder, f"{stem}{number}{extension}"))
    )


@contextmanager
def _growing_file(work: Work, file: str) -> Iterator[None]:
    """Shows how much of a file is there, for a program that does not say so."""
    is_done = threading.Event()

    def look() -> None:
        while not is_done.wait(0.5):
            work.progress(max(0, size_of(file)))

    watcher = threading.Thread(target=look, daemon=True)
    watcher.start()
    try:
        yield
    finally:
        is_done.set()
        watcher.join()
