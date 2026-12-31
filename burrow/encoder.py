"""Makes a smaller copy of a video with ffmpeg, and plays one from beginning to end as a test."""

import json
import os
import subprocess
from collections.abc import Callable, Sequence
from functools import cached_property

from .video_rules import FORMATS, VideoFacts, extension_of, read_facts
from .windows import IN_BACKGROUND, start_process

type OnProgress = Callable[[float, int], None]
"""Gets the seconds of the video that are done and the size so far. May raise to stop."""

_LONGEST_PROBE = 90
# Quality first, since nobody waits for it. SVT-AV1 is more than twice as fast, but not every build
# of ffmpeg has it.
_ENCODERS = {
    "libsvtav1": ("-preset", "3", "-crf", "28", "-svtav1-params", "tune=0"),
    "libaom-av1": ("-cpu-used", "6", "-crf", "28", "-row-mt", "1", "-tiles", "2x1"),
}


class Encoder:
    def __init__(self, programs: str) -> None:
        self._programs = programs

    def _program(self, name: str) -> str:
        return os.path.join(self._programs, f"{name}.exe")

    def _ask(self, program: str, *arguments: str) -> bytes:
        process = start_process([self._program(program), *arguments], stderr=subprocess.DEVNULL)
        try:
            return process.communicate(timeout=_LONGEST_PROBE)[0]
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            return b""

    @cached_property
    def _codec(self) -> str:
        known = self._ask("ffmpeg", "-v", "error", "-encoders").decode("utf-8", "replace").split()
        return next(name for name in _ENCODERS if name in known)

    def read_facts(self, file: str) -> VideoFacts | None:
        """None when it is not a video or cannot be read."""
        options = ("-v", "error", "-show_format", "-show_streams", "-of", "json")
        try:
            return read_facts(json.loads(self._ask("ffprobe", *options, file)))
        except (ValueError, TypeError):
            return None

    def make_smaller(self, source: str, target: str, on_progress: OnProgress) -> bool:
        """Same picture size, sound copied as it is. False if ffmpeg found anything wrong."""
        return self._follow(
            [
                *("-i", source, "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?"),
                *("-map_metadata", "0", "-map_chapters", "0"),
                *("-c:v", self._codec, *_ENCODERS[self._codec], "-pix_fmt", "yuv420p10le"),
                *("-c:a", "copy", "-c:s", "copy"),
                *("-f", FORMATS[extension_of(source)], "-movflags", "+faststart", "-y", target),
            ],
            on_progress,
        )

    def plays_completely(self, file: str, on_progress: OnProgress) -> bool:
        streams = ("-map", "0:v:0", "-map", "0:a?")
        return self._follow(["-i", file, *streams, "-f", "null", "-"], on_progress)

    def _follow(self, arguments: Sequence[str], on_progress: OnProgress) -> bool:
        strictly = ("-v", "error", "-nostdin", "-xerror", "-err_detect", "explode")
        process = start_process(
            [self._program("ffmpeg"), *strictly, "-progress", "pipe:1", *arguments],
            stderr=subprocess.DEVNULL,
            creationflags=IN_BACKGROUND,
        )
        assert process.stdout  # noqa: S101 - always a pipe
        said = {"out_time_us": 0, "total_size": 0}
        try:
            for line in process.stdout:
                name, _, value = line.decode().strip().partition("=")
                if name in said and value.isdecimal():
                    said[name] = max(said[name], int(value))
                elif name == "progress":
                    on_progress(said["out_time_us"] / 10**6, said["total_size"])
            return process.wait() == 0
        finally:
            process.kill()
            process.wait()
