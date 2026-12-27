"""Reads what a video is and takes pictures out of it, with ffprobe and ffmpeg."""

import json
import os
import subprocess
from collections.abc import Callable, Sequence

from ..vault.extras import VideoInfo
from ..windows import start_process

_JPEG = b"\xff\xd8"
_TIMEOUT = 90
_FRAMES = 8
_PREVIEW_POSITION = 0.12


class VideoProbe:
    """``source`` is always a file here or an address of the video server."""

    def __init__(self, programs: str) -> None:
        self._programs = programs

    def _run(self, program: str, arguments: Sequence[str]) -> bytes:
        command = [os.path.join(self._programs, f"{program}.exe"), "-v", "error", *arguments]
        process = start_process(command, stderr=subprocess.DEVNULL)
        try:
            return process.communicate(timeout=_TIMEOUT)[0]
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            return b""

    def read_info(self, source: str) -> VideoInfo:
        """From the first and last bytes. Empty when it cannot be read."""
        entries = "format=duration:stream=width,height,codec_name,avg_frame_rate"
        output = self._run(
            "ffprobe",
            ["-select_streams", "v:0", "-show_entries", entries, "-of", "json", source],
        )
        try:
            answer = json.loads(output)
            stream = next(iter(answer.get("streams") or ()), {})
            frames, seconds = stream.get("avg_frame_rate", "0/1").split("/")
            return VideoInfo(
                float(answer["format"].get("duration") or 0),
                stream.get("width", 0),
                stream.get("height", 0),
                stream.get("codec_name", ""),
                round(int(frames) / max(1, int(seconds)), 2),
            )
        except (ValueError, KeyError):
            return VideoInfo()

    def _take_picture(self, source: str, second: float, size: str, quality: int) -> bytes:
        scale = f"scale={size}:force_original_aspect_ratio=decrease:force_divisible_by=2"
        output = self._run(
            "ffmpeg",
            [
                *("-noaccurate_seek", "-ss", f"{second:.2f}", "-i", source, "-map", "0:v:0"),
                *("-frames:v", "1", "-vf", f"{scale},format=yuvj420p"),
                *("-q:v", str(quality), "-f", "mjpeg", "-"),
            ],
        )
        return output if output.startswith(_JPEG) else b""

    def take_preview(self, source: str, info: VideoInfo) -> bytes:
        for second in (info.duration * _PREVIEW_POSITION, 0):
            picture = self._take_picture(source, second, "480:270", 5)
            if picture:
                return picture
        return b""

    def take_frames(
        self, source: str, info: VideoInfo, should_stop: Callable[[], bool]
    ) -> list[bytes]:
        """Small pictures from all over the video, or none at all when it had to stop.

        The nearest key frame is good enough and needs little data.
        """
        frames = []
        for number in range(_FRAMES):
            if should_stop():
                return []
            second = info.duration * (number + 0.5) / _FRAMES
            frames.append(self._take_picture(source, second, "384:216", 6))
        return [frame for frame in frames if frame]
