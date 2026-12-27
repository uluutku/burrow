"""One video of the vault, fetched in parts into a locked buffer file while it is read."""

import contextlib
import os
import struct
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from enum import StrEnum

from ..files import read_bytes, write_whole
from ..messages import DamagedError, MissingError
from ..vault.part_map import PartMap
from ..vault.repository import Repository
from ..vault.storage import never
from ..windows import make_sparse, release_range
from .line_speed import LineSpeed

MB = 10**6

DATA_EXTENSION = ".video"
PARTS_EXTENSION = ".parts"
BYTES_HERE = struct.Struct("<q")

# What is known about each part of the video.
_MISSING, _COMING, _HERE = 0, 1, 2

_OPENED_PARTS_KEPT = 24
_KEPT_BEHIND = 200 * MB
_JUMP = 32 * MB
_URGENT_BYTES = 8 * MB
_LARGEST_GAP_READ = MB // 2
_SAVE_EVERY = 5
_MOST_DAMAGED_ANSWERS = 12


class Problem(StrEnum):
    MOVED = "moved"  # A clean-up put the parts into other packs.
    DAMAGED = "damaged"


class Stream:
    CONNECTIONS = 6

    def __init__(
        self,
        key: str,
        repository: Repository,
        part_map: PartMap,
        folder: str,
        line: LineSpeed,
        connections: int = CONNECTIONS,
    ) -> None:
        self.map = part_map
        self._repository = repository
        self._line = line
        self._path = os.path.join(folder, key)
        self._changed = threading.Condition()
        self._file_lock = threading.Lock()
        self._opened: OrderedDict[int, bytes] = OrderedDict()
        # Threads that wait for a part, and since when.
        self._readers: dict[int, float] = {}
        self._failures = 0
        self._closed = False
        # The part that is read now, and how far beyond it to fetch.
        self.position = 0
        self.bytes_ahead = 8 * MB
        self.problem: Problem | None = None

        os.makedirs(folder, exist_ok=True)
        self._parts = self._load_parts()
        data_path = self._path + DATA_EXTENSION
        mode = "r+b" if os.path.exists(data_path) else "w+b"
        self._file = open(data_path, mode)  # noqa: SIM115 - closed in close()
        make_sparse(self._file)
        self.bytes_here = sum(
            part_map.length[part] for part, state in enumerate(self._parts) if state == _HERE
        )
        self._saved_at = time.time()
        self._threads = [
            threading.Thread(target=self._fetch_parts, daemon=True) for _ in range(connections)
        ]
        for thread in self._threads:
            thread.start()

    def _load_parts(self) -> bytearray:
        with contextlib.suppress(OSError):
            stored = read_bytes(self._path + PARTS_EXTENSION)[: -BYTES_HERE.size]
            if len(stored) == len(self.map) and os.path.exists(self._path + DATA_EXTENSION):
                return bytearray(_HERE if part == _HERE else _MISSING for part in stored)
        return bytearray(len(self.map))

    def _save_parts(self) -> None:
        with self._file_lock:
            self._file.flush()
        write_whole(
            self._path + PARTS_EXTENSION, bytes(self._parts) + BYTES_HERE.pack(self.bytes_here)
        )
        self._saved_at = time.time()

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        for thread in self._threads:
            thread.join(8)
        self._opened.clear()
        self._save_parts()
        self._file.close()

    @property
    def had_trouble(self) -> bool:
        return self._failures > 0 or self.problem is not None

    @property
    def is_offline(self) -> bool:
        return self._failures > 4

    # ---------------------------------------------------------------- fetching

    def _fetch_until(self) -> int:
        return self.map.start[self.position] + self.bytes_ahead

    def _choose_parts(self) -> list[int] | None:
        """The next missing parts after the reading position that lie together in one pack."""
        start, parts = self.map.start, self._parts
        here = start[self.position]
        until = self._fetch_until()
        if self.seconds_waiting(at_most=3):
            # Somebody waits: the whole line for the next seconds of the film.
            until = min(until, here + _URGENT_BYTES)
        first = parts.find(_MISSING, self.position)
        if first < 0 or start[first] >= until:
            return None
        if first == self.position:
            wanted = 2 * MB
        else:
            wanted = 6 * MB if start[first] - here < 96 * MB else 16 * MB
        chosen = []
        size, part = 0, first
        pack = self.map.pack_index[first]
        until = min(until, start[first] + 4 * wanted)
        while part < len(parts) and size < wanted and start[part] < until:
            if parts[part] == _MISSING and self.map.pack_index[part] == pack:
                chosen.append(part)
                size += self.map.length[part]
            part += 1
        chosen = self._neighbours_of(first, chosen)
        for part in chosen:
            parts[part] = _COMING
        return chosen

    def _neighbours_of(self, first: int, chosen: list[int]) -> list[int]:
        """Those parts that can be read in one go without reading much in between."""
        offset, length = self.map.offset, self.map.length
        groups: list[list[int]] = []
        for part in sorted(chosen, key=offset.__getitem__):
            last = groups[-1][-1] if groups else None
            if last is None or offset[part] - offset[last] - length[last] > _LARGEST_GAP_READ:
                groups.append([])
            groups[-1].append(part)
        return next(group for group in groups if first in group)

    def _fetch_parts(self) -> None:
        while not self._closed:
            with self._changed:
                chosen = None if self.problem else self._choose_parts()
                if chosen is None:
                    self._changed.wait(0.5)
                    continue
            self._line.begin()
            try:
                self._fetch(chosen)
                self._failures = 0
            except MissingError:
                self.problem = Problem.MOVED
            except DamagedError:
                self._failures += 1
                if self._failures > _MOST_DAMAGED_ANSWERS:
                    self.problem = Problem.DAMAGED
                time.sleep(1)
            except (OSError, KeyError, ValueError):
                self._failures += 1
                time.sleep(min(10, 1 + self._failures / 3))
            finally:
                self._line.end()
                with self._changed:
                    for part in chosen:
                        if self._parts[part] == _COMING:
                            self._parts[part] = _MISSING
                    self._changed.notify_all()

    def _fetch(self, chosen: list[int]) -> None:
        offset, length, start = self.map.offset, self.map.length, self.map.start
        begin = offset[chosen[0]]
        end = max(offset[part] + length[part] for part in chosen)
        first, last = start[min(chosen)], start[max(chosen)]

        def is_unwanted() -> bool:
            """The viewer jumped elsewhere."""
            is_behind = last < start[self.position] - _JUMP
            return self._closed or is_behind or first > self._fetch_until() + _JUMP

        received = bytearray()
        waiting = iter(chosen)
        part = next(waiting, None)
        pack = self.map.packs[self.map.pack_index[chosen[0]]]
        for data in self._repository.stream_range(pack, begin, end, is_unwanted):
            received += data
            self._line.add(len(data))
            while part is not None and offset[part] + length[part] - begin <= len(received):
                position = offset[part] - begin
                self._store(part, bytes(received[position : position + length[part]]))
                part = next(waiting, None)
        if part is not None and not is_unwanted():
            raise OSError("the answer was too short")

    def _store(self, part: int, locked: bytes) -> None:
        with self._file_lock:
            self._file.seek(self.map.buffer_offset[part])
            self._file.write(locked)
        with self._changed:
            if self._parts[part] != _HERE:
                self.bytes_here += len(locked)
            self._parts[part] = _HERE
            self._changed.notify_all()
        if time.time() - self._saved_at > _SAVE_EVERY:
            self._save_parts()

    def feed(self, part: int, plain: bytes) -> None:
        """Takes a part from the file on this computer instead of from Drive."""
        locked = self._repository.master_key.lock(plain)
        if self._parts[part] == _MISSING and len(locked) == self.map.length[part]:
            self._store(part, locked)

    def drop_watched(self) -> None:
        """Gives back the room of what lies well behind the reading position."""
        until = self.map.part_at(max(0, self.map.start[self.position] - _KEPT_BEHIND))
        part = self._parts.find(_HERE, 0, until)
        while part >= 0:
            end = part
            while end < until and self._parts[end] == _HERE:
                end += 1
            with self._changed:
                for dropped in range(part, end):
                    self._parts[dropped] = _MISSING
                    self.bytes_here -= self.map.length[dropped]
            with self._file_lock:
                self._file.flush()
                offset = self.map.buffer_offset
                release_range(self._file, offset[part], offset[end])
            part = self._parts.find(_HERE, end, until)

    # ---------------------------------------------------------------- reading

    def read(self, start: int, end: int, stop: Callable[[], bool] = never) -> Iterator[bytes]:
        """The opened video from byte ``start`` to ``end``. Waits for what is not here yet."""
        part = self.map.part_at(start)
        while start < end:
            plain = self._open_part(part, stop)
            if plain is None:
                return
            part_start = self.map.start[part]
            yield plain[start - part_start : end - part_start]
            start = part_start + len(plain)
            part += 1

    def _open_part(self, part: int, stop: Callable[[], bool]) -> bytes | None:
        with self._changed:
            # A reader that has its part must not pull the position away from one that waits.
            if self._parts[part] != _HERE or not self._readers:
                self.position = part
                self._changed.notify_all()
            if part in self._opened:
                self._opened.move_to_end(part)
                return self._opened[part]
        for _ in range(3):
            if not self._wait_for(part, stop):
                return None
            with self._file_lock:
                self._file.seek(self.map.buffer_offset[part])
                locked = self._file.read(self.map.length[part])
            try:
                plain = self._repository.open_part(
                    locked, self.map.hash_of(part), self.map.plain_length[part]
                )
            except DamagedError:  # The buffer is damaged: this part is fetched again.
                with self._changed:
                    if self._parts[part] == _HERE:
                        self._parts[part] = _MISSING
                        self.bytes_here -= self.map.length[part]
                continue
            with self._changed:
                self._opened[part] = plain
                while len(self._opened) > _OPENED_PARTS_KEPT:
                    self._opened.popitem(last=False)
            return plain
        self.problem = Problem.DAMAGED
        return None

    def _wait_for(self, part: int, stop: Callable[[], bool]) -> bool:
        reader = threading.get_ident()
        with self._changed:
            try:
                while self._parts[part] != _HERE:
                    waiting_since = self._readers.setdefault(reader, time.time())
                    if self._closed or self.problem or stop():
                        return False
                    is_latest = waiting_since >= max(self._readers.values())
                    if self.position != part and is_latest:
                        self.position = part
                        self._changed.notify_all()
                    self._changed.wait(0.4)
                return True
            finally:
                self._readers.pop(reader, None)

    # ---------------------------------------------------------------- how much is here

    def seconds_waiting(self, at_most: float = float("inf")) -> float:
        """How long the longest waiting reader waits; 0 when none does, or longer than asked."""
        waiting = list(self._readers.values())
        seconds = time.time() - min(waiting) if waiting else 0
        return seconds if seconds < at_most else 0

    def missing_bytes(self, first: int) -> int:
        """What has not arrived yet from this part on."""
        lengths = self.map.plain_length
        return sum(
            lengths[part] for part in range(first, len(self.map)) if self._parts[part] != _HERE
        )

    def playable_bytes(self, first: int) -> int:
        """What can be played from this part on without a gap."""
        part = first
        while part < len(self.map) and self._parts[part] == _HERE:
            part += 1
        return self.map.start[part] - self.map.start[first]
