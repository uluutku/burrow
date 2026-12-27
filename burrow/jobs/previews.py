"""Pictures of videos, made from the file here or from the few parts of it that are needed."""

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, NamedTuple

from ..file_tree import FileState
from ..messages import BurrowError, DamagedError, Message, message
from ..paths import name_of, to_windows
from ..player.media import VideoProbe
from ..vault.extras import Kind, VideoInfo
from ..worker import Job, Work

if TYPE_CHECKING:
    from ..open_vault import OpenVault

_MB = 10**6
_WORTH_A_HEAD_START = 20 * _MB
_ROOM_FOR_HEAD_STARTS = 50 * _MB


class Pictures(NamedTuple):
    info: VideoInfo
    preview: bytes
    frames: list[bytes]


def make_pictures(probe: VideoProbe, source: str, should_stop: Callable[[], bool]) -> Pictures:
    info = probe.read_info(source)
    preview = probe.take_preview(source, info)
    frames = probe.take_frames(source, info, should_stop) if info.duration else []
    return Pictures(info, preview, frames)


@dataclass(frozen=True)
class MakePreviews(Job):
    """Fills in what is missing: first one preview per video, then frames from all over it."""

    name: ClassVar[str] = "previews"
    needs_engine: ClassVar[bool] = False
    keeps_awake: ClassVar[bool] = False
    can_be_dropped: ClassVar[bool] = True
    changes_files: ClassVar[bool] = False
    counts_as_use: ClassVar[bool] = False
    kind: Kind = Kind.PREVIEWS

    def run(self, work: Work) -> None:
        vault = work.vault
        paths = {key: path for path, key in vault.catalog.content_keys.items()}
        for snapshot in {
            vault.catalog.latest[paths[key]].snapshot for key in self._missing(vault, paths)
        }:
            vault.extras.fetch(self.kind, snapshot)
        missing = self._missing(vault, paths)
        if self.kind == Kind.PREVIEWS:
            work.step("Making preview pictures", total=len(missing), unit="videos")
        else:
            work.step("Taking frames out of the videos", total=len(missing), unit="videos")
        changed_snapshots = set()
        for count, key in enumerate(missing, 1):
            work.check_cancelled()
            if self._must_give_way(work):
                break
            if self._make(work, key, paths[key]):
                changed_snapshots.add(vault.catalog.latest[paths[key]].snapshot)
                work.progress(count)
                if self.kind == Kind.PREVIEWS and (count % 8 == 1 or count == len(missing)):
                    vault.catalog.revision += 1
        keys = vault.catalog.video_keys_by_snapshot()
        for snapshot in changed_snapshots:
            vault.extras.upload(self.kind, snapshot, keys[snapshot])
        vault.repository.packs.save()

    def _missing(self, vault: "OpenVault", keys: dict[str, str]) -> list[str]:
        return [key for key in keys if not vault.extras.has(self.kind, key)]

    def _must_give_way(self, work: Work) -> bool:
        """Everything else goes first, and the line belongs to a film that is being watched."""
        watching = work.vault.player.state
        if watching and self.kind == Kind.FRAMES:
            return True  # Asked for again when the film is closed.
        if self._others_are_waiting(work) or (watching and watching.is_preparing):
            work.vault.worker.add(self, unless_waiting=True)
            time.sleep(0.5)
            return True
        return False

    @staticmethod
    def _others_are_waiting(work: Work) -> bool:
        """Frames wait for everything else. If they counted here, the two kinds of this job would
        give way to each other for ever."""
        return any(job != MakePreviews(Kind.FRAMES) for job in work.vault.worker.waiting())

    def _make(self, work: Work, key: str, path: str) -> bool:
        """False when it did not work for a reason that may be gone next time."""
        vault = work.vault
        known = vault.extras.read_preview(key)
        if self.kind == Kind.FRAMES and not known:
            return False
        if vault.catalog.state_now(path) == FileState.BOTH:
            return self._make_from(work, key, to_windows(path), known and known[0])
        stream = vault.player.buffer.open_stream(key, vault.repository, vault.part_map_of(path))
        stream.bytes_ahead = 4 * _MB
        try:
            url = vault.player.server.url_of(key)
            return self._make_from(
                work, key, url, known and known[0], had_trouble=lambda: stream.had_trouble
            )
        finally:
            vault.player.buffer.release(key)

    def _make_from(
        self,
        work: Work,
        key: str,
        source: str,
        info: VideoInfo | None,
        had_trouble: Callable[[], bool] = lambda: False,
    ) -> bool:
        vault, probe = work.vault, work.vault.player.probe

        def should_stop() -> bool:
            return work.is_cancelled or self._others_are_waiting(work) or bool(vault.player.state)

        if self.kind == Kind.FRAMES and info:
            frames = probe.take_frames(source, info, should_stop) if info.duration else []
            if not frames and (should_stop() or had_trouble()):
                return False
            vault.extras.write_frames(key, frames)
        else:
            info = probe.read_info(source)
            picture = probe.take_preview(source, info)
            if work.is_cancelled or (not picture and had_trouble()):
                return False
            vault.extras.write_preview(key, info, picture)
        return True


@dataclass(frozen=True)
class PrepareToWatch(Job):
    """Brings whole videos into the locked buffer, for those that are bigger than the line."""

    name: ClassVar[str] = "prepare"
    needs_engine: ClassVar[bool] = False
    can_be_dropped: ClassVar[bool] = True
    changes_files: ClassVar[bool] = False
    paths: tuple[str, ...] = ()

    def run(self, work: Work) -> Message:
        catalog = work.vault.catalog
        paths = [path for path in self.paths if path in catalog.content_keys]
        total = sum(catalog.latest[path].size for path in paths)
        done = 0
        for path in paths:
            work.step(
                "Getting ready to watch: {name}", total=total, unit="bytes", name=name_of(path)
            )
            self._fetch(work, path, done)
            done += catalog.latest[path].size
        catalog.revision += 1
        return message(
            "{count:video|videos} ready. They open without waiting, even offline.",
            count=len(paths),
        )

    def _fetch(self, work: Work, path: str, done_before: int) -> None:
        vault = work.vault
        key, size = vault.catalog.content_keys[path], vault.catalog.latest[path].size
        buffer = vault.player.buffer
        stream = buffer.open_stream(key, vault.repository, vault.part_map_of(path))
        try:
            needed = size - stream.bytes_here
            room = buffer.make_room(needed)
            if room < needed:
                raise BurrowError(
                    "The buffer has no room: {name} needs {needed:size}, {room:size} is left."
                    " Raise the limit or choose another disk in the settings.",
                    name=name_of(path),
                    needed=needed,
                    room=max(0, room),
                )
            stream.bytes_ahead = size
            while True:
                work.check_cancelled()
                if vault.player.watched_path != path:
                    stream.position = 0
                    stream.bytes_ahead = size
                missing = stream.missing_bytes(0)
                work.progress(done_before + size - missing)
                if not missing:
                    return
                if stream.problem:
                    raise BurrowError(
                        "This could not be prepared. Open the video once, then try again."
                    )
                time.sleep(0.5)
        finally:
            buffer.release(key)


def keep_head_start(work: Work, file: str, key: str) -> None:
    """Keeps the first seconds and the table of contents, locked, so that a video starts at once."""
    vault = work.vault
    size = os.path.getsize(file)
    if size <= _WORTH_A_HEAD_START:
        return
    if vault.player.buffer.make_room(_ROOM_FOR_HEAD_STARTS) < _ROOM_FOR_HEAD_STARTS:
        return
    part_map = vault.extras.read_map(key, "")
    if not part_map:
        raise DamagedError("map of parts")
    stream = vault.player.buffer.open_stream(key, vault.repository, part_map, connections=0)
    try:
        with open(file, "rb") as source:
            ranges = [(0, 3 * _MB), (size - _MB, size), *_find_mp4_index(source, size)]
            parts = {
                part
                for start, end in ranges
                for part in range(
                    part_map.part_at(start), part_map.part_at(max(start, end - 1)) + 1
                )
            }
            for part in sorted(parts):
                source.seek(part_map.start[part])
                stream.feed(part, source.read(part_map.plain_length[part]))
    finally:
        vault.player.buffer.release(key)


def _find_mp4_index(source, size: int) -> list[tuple[int, int]]:
    """The table of contents of an MP4 file can lie anywhere, often at the end."""
    ranges = []
    if not source.name.lower().endswith((".mp4", ".mov", ".m4v")):
        return ranges
    position = 0
    while position + 16 <= size:
        source.seek(position)
        header = source.read(16)
        length = int.from_bytes(header[:4], "big")
        if length == 1:  # The real length follows in eight bytes.
            length = int.from_bytes(header[8:16], "big")
        length = length or size - position
        if header[4:8] == b"moov":
            ranges.append((position, min(position + length, position + 24 * _MB)))
        if length < 8:
            break
        position += length
    return ranges
