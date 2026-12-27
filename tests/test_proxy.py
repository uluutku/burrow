"""A cloud that lies about what it stored must never get past the proxy."""

import http.client
import json
import os
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from burrow.engine.engine import _RcloneServer
from burrow.engine.verifying_proxy import VerifyingProxy

from .lab import MB, PROGRAMS, digest, write

_ALWAYS = 10**6


def _damage(kind: str, body: bytes) -> bytes:
    if kind == "empty":
        return b""
    if kind == "short":
        return body[: len(body) // 2]
    return body[:-1] + bytes([body[-1] ^ 1])


class LyingCloud:
    """Stands before rclone, damages pieces, and still answers that all went well."""

    def __init__(self, rclone_port: int, kind: str, times: int) -> None:
        self.times_left = times
        cloud = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def handle_any(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                is_piece = self.command == "POST" and self.path.startswith("/data/")
                is_lie = is_piece and cloud.times_left > 0
                if is_lie:
                    cloud.times_left -= 1
                    if kind == "lost":
                        self._answer(200, {}, b"", "0")
                        return
                    body = _damage(kind, body)
                connection = http.client.HTTPConnection("127.0.0.1", rclone_port)
                skipped = ("host", "content-length", "connection")
                headers = {k: v for k, v in self.headers.items() if k.lower() not in skipped}
                connection.request(self.command, self.path, body, headers)
                answer = connection.getresponse()
                content = answer.read()
                skipped = ("content-length", "connection", "transfer-encoding")
                headers = {k: v for k, v in answer.getheaders() if k.lower() not in skipped}
                length = str(len(content))
                if self.command == "HEAD":
                    length = answer.getheader("Content-Length") or "0"
                self._answer(200 if is_lie else answer.status, headers, content, length)

            def _answer(self, status: int, headers: dict, content: bytes, length: str) -> None:
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", length)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(content)

            do_GET = do_POST = do_HEAD = do_DELETE = handle_any  # noqa: N815

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.port = self._server.server_address[1]


class Backup:
    """restic, the proxy, a lying cloud, and rclone with a folder behind it."""

    def __init__(self, root: str, kind: str, times: int) -> None:
        self.root = root
        self.source = os.path.join(root, "source")
        for number in range(3):
            write(os.path.join(self.source, f"{number}.mp4"), 9 * MB)
        folder = os.path.join(root, "cloud")
        os.makedirs(folder)
        self.rclone = _RcloneServer(rf"{PROGRAMS}\rclone.exe", folder, dict(os.environ))
        port = LyingCloud(self.rclone.port, kind, times).port if times else self.rclone.port
        self.proxy = VerifyingProxy(port, self.rclone.USER, self.rclone.password)
        self.environment = {
            **os.environ,
            "RESTIC_REPOSITORY": self.proxy.url,
            "RESTIC_PASSWORD": "test",
            "RESTIC_CACHE_DIR": os.path.join(root, "cache"),
        }
        assert self.restic("init").returncode == 0

    def restic(self, *arguments: str, timeout: float = 90) -> subprocess.CompletedProcess[bytes]:
        command = [rf"{PROGRAMS}\restic.exe", *arguments]
        return subprocess.run(
            command, env=self.environment, capture_output=True, timeout=timeout, check=False
        )

    def restore_is_identical(self) -> bool:
        target = os.path.join(self.root, "restored")
        self.restic("restore", "latest", "--target", target)
        restored = {n: digest(os.path.join(f, n)) for f, _, names in os.walk(target) for n in names}
        names = os.listdir(self.source)
        return restored == {name: digest(os.path.join(self.source, name)) for name in names}

    def close(self) -> None:
        self.rclone.process.kill()
        self.rclone.process.wait()
        self.proxy.close()


@pytest.fixture
def make_backup(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setattr("burrow.engine.verifying_proxy.time.sleep", lambda _: None)
    made: list[Backup] = []

    def make(kind: str, times: int) -> Backup:
        made.append(Backup(str(tmp_path), kind, times))
        return made[-1]

    yield make
    for backup in made:
        backup.close()


def test_honest_cloud(make_backup: Any) -> None:
    backup = make_backup("honest", 0)
    assert backup.restic("backup", backup.source).returncode == 0
    assert backup.restore_is_identical()
    assert backup.proxy.stats.repaired == 0
    assert backup.proxy.stats.verified_objects >= 3


@pytest.mark.parametrize("kind", ["empty", "short", "flipped", "lost"])
def test_damaged_pieces_are_sent_again(make_backup: Any, kind: str) -> None:
    backup = make_backup(kind, 2)
    assert backup.restic("backup", backup.source).returncode == 0
    assert backup.proxy.stats.repaired >= 1
    assert backup.restore_is_identical()
    assert backup.restic("check", "--read-data").returncode == 0


def test_cloud_that_never_stores_anything(make_backup: Any) -> None:
    backup = make_backup("empty", _ALWAYS)
    try:
        succeeded = backup.restic("backup", backup.source, timeout=8).returncode == 0
    except subprocess.TimeoutExpired:
        succeeded = False
    listed = json.loads(backup.restic("snapshots", "--json", "--no-lock").stdout or b"[]")
    assert not succeeded
    assert not listed
