"""Small videos made on the spot."""

import json
import os
import subprocess

from .lab import PROGRAMS

_SOUND = ("-f", "lavfi", "-i", "sine=440:duration=4")
PLAIN = ("-c:v", "libx264", "-preset", "ultrafast", "-b:v", "4M", "-c:a", "aac")


def make_clip(path: str, *options: str, inputs: tuple[str, ...] = _SOUND) -> str:
    """Four seconds that H.264 stores generously, so that AV1 saves a lot."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    picture = ("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=4")
    command = (*picture, *inputs, "-pix_fmt", "yuv420p", *(options or PLAIN), "-y", path)
    _run("ffmpeg", *command)
    return path


def probe(path: str) -> dict:
    return json.loads(_run("ffprobe", "-show_format", "-show_streams", "-of", "json", path))


def codec_of(path: str) -> str:
    return probe(path)["streams"][0]["codec_name"]


def plays(path: str) -> bool:
    _run("ffmpeg", "-xerror", "-i", path, "-f", "null", "-")
    return True


def _run(program: str, *arguments: str) -> bytes:
    command = [os.path.join(PROGRAMS, f"{program}.exe"), "-v", "error", *arguments]
    return subprocess.run(command, check=True, capture_output=True).stdout
