"""The calls to Google Drive, against a small server that answers like Google."""

import hashlib
import http.client
import io
import json
import re
import threading
import urllib.parse
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from burrow.messages import MissingError
from burrow.vault import storage
from burrow.vault.storage import DriveError, GoogleDrive

_FOLDER = "application/vnd.google-apps.folder"


class FakeGoogle:
    PAGE = 3

    def __init__(self) -> None:
        self.files: dict[str, dict[str, Any]] = {}
        self.token = "first token"
        self.tokens_given = 0
        # Answers that are given instead of the next real ones: (status, body)
        self.failures: list[tuple[int, bytes]] = []
        self.break_next_download = False
        google = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def handle_any(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.headers["Authorization"] != f"Bearer {google.token}":
                    self.answer(401, b"{}")
                elif google.failures:
                    self.answer(*google.failures.pop(0))
                else:
                    google.answer(self, body)

            def answer(self, status: int, body: bytes = b"") -> None:
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_DELETE = handle_any  # noqa: N815

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def add(self, name: str, parent: str, content: bytes | None) -> dict[str, Any]:
        number = len(self.files) + 1
        file: dict[str, Any] = {"id": f"id{number}", "name": name, "parents": [parent]}
        file["createdTime"] = f"2026-01-01T00:00:{number:02}Z"
        file["mimeType"] = _FOLDER if content is None else "application/octet-stream"
        if content is not None:
            file["size"] = str(len(content))
            file["md5Checksum"] = hashlib.md5(content).hexdigest()  # noqa: S324
            file["content"] = content
        self.files[file["id"]] = file
        return file

    def answer(self, handler: Any, body: bytes) -> None:
        url = urllib.parse.urlparse(handler.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        if url.path == "/drive/v3/about":
            quota = {"limit": "1000", "usage": "300"}
            about = {"storageQuota": quota, "user": {"emailAddress": "Somebody@Example.com"}}
            handler.answer(200, json.dumps(about).encode())
        elif url.path == "/upload/drive/v3/files":
            boundary = handler.headers["Content-Type"].split("boundary=")[1].encode()
            _, description, content, _ = body.split(b"--" + boundary)
            about = json.loads(description.split(b"\r\n\r\n", 1)[1])
            content = content.split(b"\r\n\r\n", 1)[1][:-2]
            file = self.add(about["name"], about["parents"][0], content)
            handler.answer(200, json.dumps({"id": file["id"]}).encode())
        elif url.path == "/drive/v3/files" and handler.command == "POST":
            about = json.loads(body)
            file = self.add(about["name"], about["parents"][0], None)
            handler.answer(200, json.dumps({"id": file["id"]}).encode())
        elif url.path == "/drive/v3/files":
            handler.answer(200, json.dumps(self._search(query)).encode())
        else:
            self._answer_about_file(handler, url.path.rsplit("/", 1)[1], query)

    def _search(self, query: dict[str, str]) -> dict[str, Any]:
        condition = query["q"]
        assert condition.endswith(" and trashed=false")
        parents = re.findall(r"'([^']+)' in parents", condition)
        name = re.search(r"name='([^']*)'", condition)
        kind = re.search(r"mimeType(!?=)'", condition)
        found = [
            {key: value for key, value in file.items() if key != "content"}
            for file in self.files.values()
            if file["parents"][0] in parents
            and (not name or file["name"] == name[1])
            and (not kind or (file["mimeType"] == _FOLDER) == (kind[1] == "="))
        ]
        start = int(query.get("pageToken", 0))
        answer: dict[str, Any] = {"files": found[start : start + self.PAGE]}
        if start + self.PAGE < len(found):
            answer["nextPageToken"] = str(start + self.PAGE)
        return answer

    def _answer_about_file(self, handler: Any, file_id: str, query: dict[str, str]) -> None:
        file = self.files.get(file_id)
        if not file:
            handler.answer(404)
        elif handler.command == "DELETE":
            del self.files[file_id]
            handler.answer(204)
        elif query.get("alt") == "media":
            start, end = map(int, handler.headers["Range"].removeprefix("bytes=").split("-"))
            content = file["content"][start : end + 1]
            if self.break_next_download:
                self.break_next_download = False
                handler.send_response(206)
                handler.send_header("Content-Length", str(len(content)))
                handler.end_headers()
                handler.wfile.write(content[:10])
                handler.close_connection = True
                return
            handler.answer(206, content)
        else:
            about = {key: value for key, value in file.items() if key != "content"}
            handler.answer(200, json.dumps(about).encode())


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGoogle]:
    google = FakeGoogle()
    port = google.server.server_address[1]

    def connect(*_: Any, **__: Any) -> http.client.HTTPConnection:
        return http.client.HTTPConnection("127.0.0.1", port, timeout=10)

    def give_token(_: str, data: bytes, timeout: int) -> io.BytesIO:  # noqa: ARG001
        assert dict(urllib.parse.parse_qsl(data.decode()))["refresh_token"] == "for refreshing"
        google.tokens_given += 1
        return io.BytesIO(json.dumps({"access_token": google.token, "expires_in": 3600}).encode())

    monkeypatch.setattr(storage.http.client, "HTTPSConnection", connect)
    monkeypatch.setattr(storage.urllib.request, "urlopen", give_token)
    monkeypatch.setattr(storage.time, "sleep", lambda _: None)
    yield google
    google.server.shutdown()


@pytest.fixture
def drive(google: FakeGoogle) -> Iterator[GoogleDrive]:  # noqa: ARG001
    token = json.dumps({"access_token": "old", "refresh_token": "for refreshing"})
    drive = GoogleDrive({"client_id": "a", "client_secret": "b", "token": token}, "Burrow")
    yield drive
    drive.close()


def test_write_find_read_and_delete(google: FakeGoogle, drive: GoogleDrive) -> None:
    assert drive.find(["data", "a"]) == []
    assert not google.files  # Looking for something makes no folders.
    content = bytes(range(256)) * 1000 + b"\r\n--\r\n"
    written = drive.write(["data", "00", "a"], content)
    assert (written.size, written.md5) == (len(content), hashlib.md5(content).hexdigest())  # noqa: S324
    assert [file["name"] for file in google.files.values()] == ["Burrow", "data", "00", "a"]
    assert [item.id for item in drive.find(["data", "00", "a"])] == [written.id]
    assert b"".join(drive.read(written.id, 0, len(content))) == content
    assert b"".join(drive.read(written.id, 100, 70_000)) == content[100:70_000]
    drive.delete(written.id)
    drive.delete(written.id)  # Gone already, which is just as good.
    assert drive.find(["data", "00", "a"]) == []
    with pytest.raises(MissingError):
        list(drive.read(written.id, 0, 5))


def test_newest_of_two_objects_with_the_same_name_comes_first(drive: GoogleDrive) -> None:
    first, second = drive.write(["a"], b"1"), drive.write(["a"], b"2")
    assert [item.id for item in drive.find(["a"])] == [second.id, first.id]


def test_walk_through_many_folders_and_pages(drive: GoogleDrive) -> None:
    names: set[tuple[str, ...]] = {("data", f"{n % 9:02}", str(n)) for n in range(60)}
    names.add(("config",))
    for name in names:
        drive.write(list(name), b"x")
    folders: dict[tuple[str, ...], str] = {}
    assert {name for name, _ in drive.walk([], folders=folders)} == names
    assert len(folders) == 10
    assert {name for name, _ in drive.walk(["data", "03"])} == {
        (name[2],) for name in names if name[1:2] == ("03",)
    }
    assert [name for name, _ in drive.list_folder([])] == ["config"]


def test_expired_token_and_short_failures(google: FakeGoogle, drive: GoogleDrive) -> None:
    drive.write(["a"], b"1")
    google.token = "second token"
    assert len(drive.find(["a"])) == 1
    assert google.tokens_given == 2
    google.failures = [(500, b""), (503, b""), (403, b'{"reason": "userRateLimitExceeded"}')]
    assert len(drive.find(["a"])) == 1
    assert not google.failures


def test_lasting_failures_are_not_repeated(google: FakeGoogle, drive: GoogleDrive) -> None:
    drive.make_folder([])
    google.failures = [(403, b'{"reason": "storageQuotaExceeded"}'), (400, b"")]
    with pytest.raises(DriveError):
        drive.write(["a"], b"1")
    assert len(google.failures) == 1


def test_download_that_ends_early_is_an_error(google: FakeGoogle, drive: GoogleDrive) -> None:
    item = drive.write(["a"], b"x" * 1000)
    google.break_next_download = True
    with pytest.raises(OSError):
        list(drive.read(item.id, 0, 1000))
    assert b"".join(drive.read(item.id, 0, 1000)) == b"x" * 1000


def test_account(drive: GoogleDrive) -> None:
    assert drive.free_bytes() == 700
    assert drive.account() == "somebody@example.com"
