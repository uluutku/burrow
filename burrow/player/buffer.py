"""The folder with the locked parts of videos that were watched or prepared."""

import contextlib
import os
import shutil
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection
from typing import NamedTuple

from ..files import remove_if_there
from ..vault.part_map import PartMap
from ..vault.repository import Repository
from .line_speed import LineSpeed
from .stream import BYTES_HERE, DATA_EXTENSION, MB, PARTS_EXTENSION, Stream

_KEPT_FREE = 10 * 10**9
_ROOM_WHILE_PLAYING = 200 * MB


class BufferedVideo(NamedTuple):
    last_used: float
    size: int
    key: str


class VideoBuffer:
    def __init__(self, folder: str, limit: int, line: LineSpeed, note: Callable[[str], None]):
        self.folder = folder
        self.limit = limit
        self._line = line
        self._note = note
        self._lock = threading.RLock()
        self._streams: dict[str, Stream] = {}
        self._users: Counter[str] = Counter()
        self._closed = False
        threading.Thread(target=self._keep_inside_limit, daemon=True).start()

    def close(self) -> None:
        self._closed = True

    # ---------------------------------------------------------------- open videos

    @property
    def is_in_use(self) -> bool:
        return bool(self._streams)

    def stream(self, key: str) -> Stream | None:
        return self._streams.get(key)

    def open_stream(
        self,
        key: str,
        repository: Repository,
        part_map: PartMap,
        connections: int = Stream.CONNECTIONS,
    ) -> Stream:
        """Several users share one stream, so everyone has to release it again."""
        with self._lock:
            stream = self._streams.get(key)
            if stream and stream.problem:
                stream.close()
                stream = None
            if not stream:
                stream = Stream(key, repository, part_map, self.folder, self._line, connections)
                self._streams[key] = stream
            self._users[key] += 1
            return stream

    def release(self, key: str) -> None:
        with self._lock:
            self._users[key] -= 1
            if self._users[key] <= 0:
                del self._users[key]
                self._streams.pop(key).close()

    # ---------------------------------------------------------------- room

    def videos(self) -> list[BufferedVideo]:
        """What is kept here, the one that was not used for the longest time first."""
        videos = []
        for entry in os.scandir(self.folder) if os.path.isdir(self.folder) else ():
            if not entry.name.endswith(DATA_EXTENSION):
                continue
            key = entry.name.removesuffix(DATA_EXTENSION)
            stream = self._streams.get(key)
            # Windows is late with the true size of a sparse file, so it is noted beside it.
            last_used, size = _read_note(entry.path.removesuffix(DATA_EXTENSION) + PARTS_EXTENSION)
            videos.append(BufferedVideo(last_used, stream.bytes_here if stream else size, key))
        return sorted(videos)

    def bytes_used(self) -> int:
        return sum(video.size for video in self.videos())

    def bytes_free_on_disk(self) -> int:
        os.makedirs(self.folder, exist_ok=True)
        return shutil.disk_usage(self.folder).free

    def make_room(self, needed: int = 0) -> int:
        """Removes the oldest videos if necessary. Returns how much may still be written."""
        with self._lock:
            videos = self.videos()
            used = sum(video.size for video in videos)

            def room() -> int:
                return min(self.limit - used, self.bytes_free_on_disk() - _KEPT_FREE)

            for video in videos:
                if room() >= needed:
                    break
                if video.key not in self._streams:
                    self._remove(video.key)
                    used -= video.size
            return room()

    def clear(self) -> None:
        for video in self.videos():
            self._remove(video.key)

    def keep_only(self, keys: Collection[str]) -> None:
        for video in self.videos():
            if video.key not in keys:
                self._remove(video.key)

    def _remove(self, key: str) -> None:
        with self._lock:
            if key in self._streams:
                return
            for extension in (DATA_EXTENSION, PARTS_EXTENSION):
                remove_if_there(os.path.join(self.folder, key + extension))

    def _keep_inside_limit(self) -> None:
        while not self._closed:
            time.sleep(2)
            try:
                if not self._streams:
                    continue
                room = self.make_room(_ROOM_WHILE_PLAYING)
                if room < _ROOM_WHILE_PLAYING:
                    for stream in list(self._streams.values()):
                        stream.drop_watched()
                        most_ahead = max(16 * MB, 100 * MB + min(0, room))
                        stream.bytes_ahead = min(stream.bytes_ahead, most_ahead)
            except (OSError, ValueError) as error:  # The disk is gone, or a stream just closed.
                self._note(f"buffer: {type(error).__name__}")


def _read_note(path: str) -> tuple[float, int]:
    with contextlib.suppress(OSError), open(path, "rb") as file:
        file.seek(-BYTES_HERE.size, os.SEEK_END)
        return os.fstat(file.fileno()).st_mtime, BYTES_HERE.unpack(file.read())[0]
    return 0.0, 0
