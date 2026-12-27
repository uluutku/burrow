"""The window that shows the video."""

import contextlib
import json
import os
import secrets
import subprocess
import threading
import time
from collections.abc import Sequence
from typing import Any

from ..windows import start_process

_OPTIONS = (
    *("--no-config", "--idle=yes", "--force-window=no", "--no-terminal", "--ytdl=no"),
    *("--vo=gpu-next,gpu", "--profile=fast", "--autofit-larger=85%x85%", "--title=${media-title}"),
    *("--cache=yes", "--demuxer-max-bytes=256MiB", "--demuxer-max-back-bytes=64MiB"),
    *("--cache-pause-initial=no", "--network-timeout=36000"),
    *("--save-position-on-quit=no", "--save-watch-history=no", "--media-controls=no"),
    *("--sub-auto=no", "--osd-duration=2500", "--osd-font-size=32"),
)


class Mpv:
    """Names and addresses go through a pipe and not through the command line, which every other
    program on this computer can read. mpv writes no history and remembers no positions."""

    def __init__(self, programs: str, options: Sequence[str] = ()) -> None:
        pipe = rf"\\.\pipe\burrow-{secrets.token_hex(8)}"
        self._process = start_process(
            [
                os.path.join(programs, "mpv.exe"),
                *(*_OPTIONS, *options, f"--input-ipc-server={pipe}"),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._lock = threading.Lock()
        self._received = b""
        self._requests = 0
        self._pipe = self._connect(pipe)

    def _connect(self, pipe: str):
        for _ in range(150):
            with contextlib.suppress(OSError):
                return open(pipe, "r+b", buffering=0)
            time.sleep(0.1)
            if not self.is_running():
                break
        self.close()
        raise OSError("mpv did not start")

    def command(self, *arguments: Any) -> Any:
        """The answer of mpv, or None when it could not do it."""
        with self._lock:
            self._requests += 1
            request = {"command": arguments, "request_id": self._requests}
            self._pipe.write(json.dumps(request).encode() + b"\n")
            while True:
                answer = json.loads(self._read_line())
                if "event" not in answer and answer.get("request_id") == self._requests:
                    return answer.get("data") if answer.get("error") == "success" else None

    def _read_line(self) -> bytes:
        while b"\n" not in self._received:
            data = self._pipe.read(65536)
            if not data:
                raise OSError("mpv was closed")
            self._received += data
        line, self._received = self._received.split(b"\n", 1)
        return line

    def get(self, name: str) -> Any:
        return self.command("get_property", name)

    def set(self, name: str, value: Any) -> None:
        self.command("set_property", name, value)

    def show_text(self, text: str, milliseconds: int) -> None:
        self.command("show-text", text, milliseconds)

    def is_running(self) -> bool:
        return self._process.poll() is None

    def wait(self, seconds: float) -> None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._process.wait(seconds)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._process.kill()
