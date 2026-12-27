"""Counts the bytes that rclone really hands to the internet.

rclone's own numbers run ahead, because it fills its upload buffers first. So it is sent through
this local CONNECT tunnel. The bytes are encrypted, and only Google's API hosts are let through.
"""

import contextlib
import re
import socket
import threading

_CONNECT = re.compile(rb"CONNECT ([a-z0-9.-]+):443 ")
_ALLOWED_DOMAINS = (".googleapis.com", ".google.com")
_LONGEST_HEADER = 8192


class TrafficMeter:
    def __init__(self) -> None:
        self.sent = 0
        self._lock = threading.Lock()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._listener.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        self._listener.close()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        with client, contextlib.suppress(OSError):
            client.settimeout(30)
            wanted = _CONNECT.match(_read_header(client))
            host = wanted[1].decode() if wanted else ""
            if not f".{host}".endswith(_ALLOWED_DOMAINS):
                client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return
            with socket.create_connection((host, 443), 30) as server:
                # Small enough that "sent" stays close to what has left this computer.
                server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 512 * 1024)
                client.settimeout(None)
                server.settimeout(None)
                client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                downstream = threading.Thread(target=_pipe, args=(server, client), daemon=True)
                downstream.start()
                self._count_upstream(client, server)
                downstream.join()

    def _count_upstream(self, client: socket.socket, server: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := client.recv(64 * 1024):
                server.sendall(data)
                with self._lock:
                    self.sent += len(data)
        with contextlib.suppress(OSError):
            server.shutdown(socket.SHUT_WR)


def _read_header(client: socket.socket) -> bytes:
    """Byte by byte, because nothing after the header may be swallowed."""
    header = b""
    while b"\r\n\r\n" not in header and len(header) < _LONGEST_HEADER:
        data = client.recv(1)
        if not data:
            break
        header += data
    return header


def _pipe(source: socket.socket, target: socket.socket) -> None:
    with contextlib.suppress(OSError):
        while data := source.recv(64 * 1024):
            target.sendall(data)
    with contextlib.suppress(OSError):
        target.shutdown(socket.SHUT_RDWR)
