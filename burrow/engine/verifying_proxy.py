"""A proxy between restic and ``rclone serve restic`` that does not believe the cloud.

    restic --> this proxy --> rclone (crypt) --> cloud

The answer to an upload is ignored. For a big object the proxy asks the cloud afresh for the size
and hash of what it stored. Small objects, and objects for which no hash can be had, are downloaded
back and compared by SHA-256. Only then does restic get "ok". An object that is missing, empty,
short or altered is deleted and uploaded again; after the last try restic gets an error. So a file
is never listed as stored on the word of the cloud provider alone.
"""

import base64
import contextlib
import hashlib
import http.client
import json
import re
import secrets
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import IO

type ConfirmUpload = Callable[[str, str, IO[bytes]], str | None]
"""(kind, name, content) -> "" when the hash is right, a reason when not, None when unknown."""

_NAMED_OBJECT = re.compile(r"^/(data|index|snapshots|keys|locks)/([0-9a-f]{64})$")
_HOP_BY_HOP = {
    *("connection", "transfer-encoding", "keep-alive", "content-length", "host", "authorization"),
}
_CHUNK = 256 * 1024
_CONFIRMED_BY_HASH_FROM = 1024**2
_KEPT_IN_MEMORY = 160 * 1024**2
# restic would go on asking for a damaged object for 15 minutes.
_READS_OF_DAMAGED_OBJECT = 4


@dataclass
class UploadStats:
    sent: int = 0
    wasted: int = 0
    verified_objects: int = 0
    verified_bytes: int = 0
    repaired: int = 0


class _CountingReader:
    """A file whose reads are counted, for the speed display."""

    def __init__(self, file: IO[bytes], count: Callable[[int], None]) -> None:
        self._file = file
        self._count = count

    def read(self, size: int = -1) -> bytes:
        data = self._file.read(size)
        self._count(len(data))
        return data


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        """A killed restic closes its connections in the middle; that is no news."""


class VerifyingProxy:
    TRIES = 4
    SECONDS_BETWEEN_QUESTIONS = 30

    def __init__(
        self,
        rclone_port: int,
        user: str,
        password: str,
        *,
        confirm: ConfirmUpload | None = None,
        find_obstacle: Callable[[], str] | None = None,
        log: Callable[[str], None] = lambda _: None,
    ) -> None:
        """``find_obstacle`` tells why the cloud takes no uploads, "" when it does take them."""
        self._rclone_port = rclone_port
        self._confirm = confirm
        self._find_obstacle = find_obstacle
        self._log = log
        self._authorization = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self._stats_lock = threading.Lock()
        self._obstacle_lock = threading.Lock()
        self._failed_reads: dict[tuple[str, str], int] = {}
        self._known_damaged: set[str] = set()
        self._closed = False
        self.stats = UploadStats()
        # What an upload is waiting for, for the user.
        self.obstacle = ""
        # Files that never change, by path. restic asks for the config and key at every start.
        self.constant_files: dict[str, bytes] = {}

        self._server = _Server(("127.0.0.1", 0), self._make_handler())
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"rest:http://{user}:{password}@127.0.0.1:{self._server.server_address[1]}/"

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

            def do_GET(self) -> None:
                if proxy._is_allowed(self):
                    proxy._forward(self)

            do_HEAD = do_DELETE = do_GET  # noqa: N815

            def do_POST(self) -> None:
                if proxy._is_allowed(self):
                    proxy._receive(self)

        return Handler

    def close(self) -> None:
        self._closed = True
        self._server.shutdown()
        self._server.server_close()

    def reset(self) -> None:
        """Before the next job of the same session."""
        with self._stats_lock:
            self.stats = UploadStats()
        self._failed_reads.clear()
        self._known_damaged = set()

    def expect_damaged(self, packs: Iterable[str]) -> None:
        """These packs are known to be bad: restic goes on to the intact ones at once."""
        self._known_damaged = {f"/data/{pack}" for pack in packs}
        for path in self._known_damaged:
            for byte_range in ("", "bytes=0-"):
                self._failed_reads[path, byte_range] = _READS_OF_DAMAGED_OBJECT

    # ---------------------------------------------------------------- talking to both sides

    def _is_allowed(self, handler: BaseHTTPRequestHandler) -> bool:
        given = handler.headers.get("Authorization", "")
        if secrets.compare_digest(given.encode(), self._authorization.encode()):
            return True
        handler.close_connection = True
        self._reply(handler, 401)
        return False

    @contextlib.contextmanager
    def _ask_rclone(
        self,
        method: str,
        path: str,
        body: _CountingReader | IO[bytes] | None = None,
        headers: dict[str, str] | None = None,
    ):
        connection = http.client.HTTPConnection("127.0.0.1", self._rclone_port, blocksize=_CHUNK)
        try:
            headers = {**(headers or {}), "Authorization": self._authorization}
            connection.request(method, path, body, headers)
            yield connection.getresponse()
        finally:
            connection.close()

    @staticmethod
    def _reply(
        handler: BaseHTTPRequestHandler,
        status: int,
        body: bytes = b"",
        headers: Iterable[tuple[str, str]] = (),
    ) -> None:
        handler.send_response(status)
        for name, value in headers:
            handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        if body and handler.command != "HEAD":
            handler.wfile.write(body)

    def _add(self, **changes: int) -> None:
        with self._stats_lock:
            for name, change in changes.items():
                setattr(self.stats, name, getattr(self.stats, name) + change)

    # ---------------------------------------------------------------- reading and deleting

    def _forward(self, handler: BaseHTTPRequestHandler) -> None:
        path = handler.path
        if handler.command != "DELETE" and (
            path in self.constant_files or (path == "/keys/" and self.constant_files)
        ):
            self._reply_from_memory(handler)
            return
        # Counted by range, so that the intact parts of a damaged object stay readable.
        read = (path, handler.headers.get("Range", ""))
        is_object = handler.command == "GET" and bool(_NAMED_OBJECT.match(path))
        if is_object and self._failed_reads.get(read, 0) >= _READS_OF_DAMAGED_OBJECT:
            self._reply(handler, 404)
            return
        if is_object and path in self._known_damaged:
            self._forward_from_damaged(handler, read)
            return
        with self._ask_rclone(handler.command, path, headers=_passed_on(handler)) as response:
            if is_object and response.status >= 500:
                self._note_failed_read(read)
            if self._pass_on_response(handler, response):
                if is_object and response.status < 300:
                    self._failed_reads.pop(read, None)
            else:
                # restic sees a broken read, never a short one that looks complete.
                self._note_failed_read(read)
                handler.close_connection = True

    def _forward_from_damaged(self, handler: BaseHTTPRequestHandler, read: tuple[str, str]) -> None:
        """Tries again right here, because restic would wait much longer between its tries.

        One failure proves nothing: what cannot be read now is given up for good.
        """
        for attempt in range(_READS_OF_DAMAGED_OBJECT):
            time.sleep(attempt / 2)
            try:
                with self._ask_rclone("GET", read[0], headers=_passed_on(handler)) as response:
                    content = response.read()
                    if response.status < 300:
                        headers = [
                            (name, value)
                            for name, value in response.getheaders()
                            if name.lower() not in _HOP_BY_HOP
                        ]
                        self._reply(handler, response.status, content, headers)
                        return
            except (OSError, http.client.HTTPException):
                continue
        self._failed_reads[read] = _READS_OF_DAMAGED_OBJECT
        self._reply(handler, 404)

    def _note_failed_read(self, read: tuple[str, str]) -> None:
        self._failed_reads[read] = self._failed_reads.get(read, 0) + 1

    @staticmethod
    def _pass_on_response(
        handler: BaseHTTPRequestHandler, response: http.client.HTTPResponse
    ) -> bool:
        """False when the cloud stopped before everything had arrived."""
        size = response.getheader("Content-Length")
        whole = response.read() if size is None else None
        handler.send_response(response.status)
        for name, value in response.getheaders():
            if name.lower() not in _HOP_BY_HOP:
                handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(whole)) if whole is not None else str(size))
        handler.end_headers()
        if handler.command == "HEAD":
            return True
        if whole is not None:
            handler.wfile.write(whole)
            return True
        left = int(size or 0)
        while left:
            try:
                data = response.read(min(left, _CHUNK))
            except (OSError, http.client.HTTPException):
                data = b""
            if not data:
                return False
            handler.wfile.write(data)
            left -= len(data)
        return True

    def _reply_from_memory(self, handler: BaseHTTPRequestHandler) -> None:
        if handler.path == "/keys/":
            keys = [
                {"name": path.removeprefix("/keys/"), "size": len(content)}
                for path, content in self.constant_files.items()
                if path.startswith("/keys/")
            ]
            content_type = ("Content-Type", "application/vnd.x.restic.rest.v2")
            self._reply(handler, 200, json.dumps(keys).encode(), [content_type])
            return
        content = self.constant_files[handler.path]
        wanted = re.match(r"bytes=(\d+)-(\d*)$", handler.headers.get("Range", ""))
        if not wanted:
            self._reply(handler, 200, content)
            return
        start = int(wanted[1])
        part = content[start : int(wanted[2]) + 1 if wanted[2] else None]
        content_range = f"bytes {start}-{start + len(part) - 1}/{len(content)}"
        self._reply(handler, 206, part, [("Content-Range", content_range)])

    # ---------------------------------------------------------------- uploading

    def _receive(self, handler: BaseHTTPRequestHandler) -> None:
        size = int(handler.headers.get("Content-Length") or 0)
        with tempfile.SpooledTemporaryFile(max_size=_KEPT_IN_MEMORY) as content:
            left = size
            while left:
                data = handler.rfile.read(min(left, _CHUNK))
                if not data:
                    handler.close_connection = True
                    return
                content.write(data)
                left -= len(data)
            named = _NAMED_OBJECT.match(handler.path)
            if named:
                self._upload_until_verified(handler, named[1], named[2], content, size)
            else:
                content.seek(0)
                headers = {"Content-Length": str(size)}
                with self._ask_rclone("POST", handler.path, content, headers) as response:
                    self._reply(handler, response.status, response.read())

    def _upload_until_verified(
        self, handler: BaseHTTPRequestHandler, kind: str, name: str, content: IO[bytes], size: int
    ) -> None:
        path, attempt, problem = handler.path, 0, ""
        while attempt < self.TRIES or self._wait_until_possible():
            attempt = attempt % self.TRIES + 1
            if attempt > 1:
                time.sleep(3 * (attempt - 1))
            answer = self._upload(path, content, size)
            if kind == "locks":  # Short-lived, and restic checks them itself.
                self._reply(handler, answer if isinstance(answer, int) else 502)
                return
            problem = self._find_problem(kind, name, content, size)
            if not problem:
                self._forget_failed_reads(path)
                self._add(verified_objects=1, verified_bytes=size, repaired=int(attempt > 1))
                self._reply(handler, 200)
                return
            self._add(wasted=size)
            self._log(f"{kind}/{name[:12]} try {attempt}: upload {answer}, check: {problem}")
            with (
                contextlib.suppress(OSError, http.client.HTTPException),
                self._ask_rclone("DELETE", path) as response,
            ):
                response.read()
        self._reply(handler, 500, problem.encode())

    def _upload(self, path: str, content: IO[bytes], size: int) -> int | str:
        """The answer is only good for the log. What counts is what the cloud holds afterwards."""
        content.seek(0)
        counted = _CountingReader(content, lambda count: self._add(sent=count))
        try:
            headers = {"Content-Length": str(size)}
            with self._ask_rclone("POST", path, counted, headers) as response:
                response.read()
                return response.status
        except (OSError, http.client.HTTPException) as error:
            return type(error).__name__

    def _find_problem(self, kind: str, name: str, content: IO[bytes], size: int) -> str:
        if self._confirm and size >= _CONFIRMED_BY_HASH_FROM:
            answer = self._confirm(kind, name, content)
            if answer is not None:
                return answer
        return self._read_back(f"/{kind}/{name}", name, size)

    def _read_back(self, path: str, sha256: str, size: int) -> str:
        """Downloads an object. Returns "" when the cloud really holds these bytes."""
        digest, received = hashlib.sha256(), 0
        try:
            with self._ask_rclone("GET", path) as response:
                if response.status != 200:
                    return f"not found (HTTP {response.status})"
                while data := response.read(_CHUNK):
                    digest.update(data)
                    received += len(data)
        except (OSError, http.client.HTTPException) as error:
            return type(error).__name__
        if received != size:
            return f"{received} of {size} bytes"
        return "" if digest.hexdigest() == sha256 else "content differs"

    def _forget_failed_reads(self, path: str) -> None:
        for read in [read for read in list(self._failed_reads) if read[0] == path]:
            self._failed_reads.pop(read, None)

    def _wait_until_possible(self) -> bool:
        """After the last try: is the cloud full, over its daily limit or out of reach?

        Then this waits until that is over and returns True, which means: try again.
        """
        if not self._find_obstacle:
            return False
        waited = False
        while not self._closed:
            with self._obstacle_lock:
                self.obstacle = self._find_obstacle()
            if not self.obstacle:
                return waited
            waited = True
            for _ in range(self.SECONDS_BETWEEN_QUESTIONS):
                if self._closed:
                    break
                time.sleep(1)
        return False


def _passed_on(handler: BaseHTTPRequestHandler) -> dict[str, str]:
    return {k: v for k, v in handler.headers.items() if k.lower() not in _HOP_BY_HOP}
