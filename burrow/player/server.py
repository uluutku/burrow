"""Hands videos to mpv and ffmpeg, only on this computer and only with the key in the address."""

import re
import secrets
import select
import socket
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .stream import Stream

_RANGE = re.compile(r"bytes=(\d+)-(\d*)")


class VideoServer:
    def __init__(self, find_stream: Callable[[str], Stream | None]) -> None:
        self._token = secrets.token_urlsafe(24)
        token = self._token

        class Handler(_Handler):
            def find_stream(self) -> Stream | None:
                parts = self.path.split("/")
                if len(parts) != 3 or not secrets.compare_digest(parts[1], token):
                    return None
                return find_stream(parts[2])

        self._http = _QuietServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._http.serve_forever, daemon=True).start()

    def url_of(self, key: str) -> str:
        return f"http://127.0.0.1:{self._http.server_address[1]}/{self._token}/{key}"

    def close(self) -> None:
        self._http.shutdown()
        self._http.server_close()


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A player that closes its connection is nothing to report."""


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def find_stream(self) -> Stream | None:
        raise NotImplementedError

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Nothing about what is watched is written anywhere."""

    def do_HEAD(self) -> None:
        self._answer(with_content=False)

    def do_GET(self) -> None:
        self._answer(with_content=True)

    def _answer(self, *, with_content: bool) -> None:
        stream = self.find_stream()
        if not stream:
            self._send_headers(404, {"Content-Length": 0})
            return
        size = stream.map.size
        wanted = _RANGE.match(self.headers.get("Range", ""))
        start = int(wanted[1]) if wanted else 0
        end = min(size, int(wanted[2]) + 1) if wanted and wanted[2] else size
        if start >= size:
            self._send_headers(416, {"Content-Range": f"bytes */{size}", "Content-Length": 0})
            return
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Type": "application/octet-stream",
            "Content-Length": end - start,
        }
        if wanted:
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
        self._send_headers(206 if wanted else 200, headers)
        if with_content:
            self.close_connection = True
            # A small buffer, so that the reading position is where the player really is.
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
            try:
                for data in stream.read(start, end, self._is_client_gone):
                    self.wfile.write(data)
            except OSError:
                pass  # The player closed the connection, for example to jump elsewhere.

    def _send_headers(self, status: int, headers: dict[str, Any]) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, str(value))
        self.end_headers()

    def _is_client_gone(self) -> bool:
        try:
            readable = select.select([self.connection], [], [], 0)[0]
            return bool(readable) and not self.connection.recv(1, socket.MSG_PEEK)
        except OSError:
            return True
