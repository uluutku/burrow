"""Where the locked objects lie: Google Drive, or a folder on this computer for the tests."""

import contextlib
import hashlib
import http.client
import json
import os
import secrets
import ssl
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Protocol

from ..messages import MissingError
from .rclone_crypt import LOCKED_BLOCK_SIZE

LockedPath = Sequence[str]
Progress = Callable[[int], None]


def ignore_progress(_: int) -> None:
    pass


def never() -> bool:
    return False


@dataclass(frozen=True)
class StoredObject:
    id: str
    size: int
    md5: str
    created: str = ""


class Storage(Protocol):
    """Objects are named by locked paths below the folder of the vault."""

    def find(self, path: LockedPath) -> list[StoredObject]:
        """Every object with this name, the newest first. Drive allows several."""
        ...

    def list_folder(self, path: LockedPath) -> list[tuple[str, StoredObject]]: ...

    def walk(
        self,
        path: LockedPath,
        progress: Progress = ignore_progress,
        folders: dict[tuple[str, ...], str] | None = None,
    ) -> list[tuple[tuple[str, ...], StoredObject]]:
        """Every object below a folder. ``folders`` receives the ids of the folders."""
        ...

    def read(
        self, object_id: str, start: int, end: int, stop: Callable[[], bool] = never
    ) -> Iterator[bytes]: ...

    def write(self, path: LockedPath, data: bytes) -> StoredObject:
        """Returns what the storage reports afterwards, not what was sent."""
        ...

    def make_folder(self, path: LockedPath) -> None: ...

    def delete(self, object_id: str) -> None: ...

    def free_bytes(self) -> int | None:
        """None for an account without a limit."""
        ...

    def close(self) -> None: ...


class DriveError(OSError):
    def __init__(self, status: int) -> None:
        super().__init__(f"Drive answered with {status}")
        self.status = status

    @property
    def is_limit(self) -> bool:
        return self.status in (403, 429)


class GoogleDrive:
    """The few calls that are needed, over connections that stay open."""

    _HOST = "www.googleapis.com"
    _FOLDER = "application/vnd.google-apps.folder"
    _FIELDS = "nextPageToken,files(id,name,size,md5Checksum,mimeType,parents,createdTime)"
    _TRIES = 5
    _FOLDERS_PER_QUESTION = 40

    def __init__(self, settings: dict[str, str], folder: str) -> None:
        token = json.loads(settings["token"])
        self._client = {
            "client_id": settings["client_id"],
            "client_secret": settings["client_secret"],
            "refresh_token": token.get("refresh_token"),
            "grant_type": "refresh_token",
        }
        self._folder = folder
        self._access_token: str = token["access_token"]
        self._token_expires = 0.0
        self._token_lock = threading.Lock()
        self._connections = threading.local()
        self._ssl = ssl.create_default_context()
        self._folder_ids: dict[tuple[str, ...], str] = {}
        self._pool = ThreadPoolExecutor(8)

    # requests

    def _get_access_token(self, rejected: str | None = None) -> str:
        with self._token_lock:
            if rejected == self._access_token or time.time() > self._token_expires:
                data = urllib.parse.urlencode(self._client).encode()
                url = "https://oauth2.googleapis.com/token"
                with urllib.request.urlopen(url, data, timeout=20) as response:
                    answer = json.load(response)
                self._access_token = answer["access_token"]
                self._token_expires = time.time() + answer.get("expires_in", 3600) - 120
            return self._access_token

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> http.client.HTTPResponse:
        """Returns the open response. The caller reads it to the end or drops the connection."""
        problem: OSError = OSError("no try")
        rejected = None
        for attempt in range(self._TRIES):
            if attempt:
                time.sleep(min(8, 0.3 * 2 ** (attempt - 1)) + secrets.randbelow(200) / 1000)
            try:
                token = self._get_access_token(rejected)
                response = self._send(method, path, body, headers or {}, token)
                if response.status < 400:
                    return response
                answer = response.read()
            except (http.client.HTTPException, OSError) as error:
                self._drop_connection()
                problem = OSError(str(error) or type(error).__name__)
                continue
            if response.status == 404:
                raise MissingError(path[:40])
            problem = DriveError(response.status)
            rejected = token if response.status == 401 else None
            is_rate_limit = response.status == 429 or b"ateLimit" in answer
            if response.status < 500 and not rejected and not is_rate_limit:
                raise problem
        raise problem

    def _send(
        self, method: str, path: str, body: bytes | None, headers: dict[str, str], token: str
    ) -> http.client.HTTPResponse:
        connection = getattr(self._connections, "current", None)
        if connection is None:
            connection = http.client.HTTPSConnection(self._HOST, timeout=30, context=self._ssl)
            self._connections.current = connection
        connection.request(method, path, body, {"Authorization": f"Bearer {token}", **headers})
        return connection.getresponse()

    def _drop_connection(self) -> None:
        connection = getattr(self._connections, "current", None)
        self._connections.current = None
        if connection:
            connection.close()

    def _get_json(self, path: str, **query: str | int) -> Any:
        return json.loads(self._request("GET", f"{path}?{urllib.parse.urlencode(query)}").read())

    def _query(self, condition: str) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        page = {}
        while True:
            answer = self._get_json(
                "/drive/v3/files",
                q=f"{condition} and trashed=false",
                pageSize=1000,
                fields=self._FIELDS,
                **page,
            )
            files += answer.get("files", [])
            if not answer.get("nextPageToken"):
                return files
            page = {"pageToken": answer["nextPageToken"]}

    @staticmethod
    def _to_object(file: dict[str, Any]) -> StoredObject:
        return StoredObject(
            file["id"],
            int(file.get("size", 0)),
            file.get("md5Checksum", ""),
            file.get("createdTime", ""),
        )

    # folders

    def _folder_id(self, path: LockedPath, *, create: bool = False) -> str | None:
        key = tuple(path)
        if key in self._folder_ids:
            return self._folder_ids[key]
        parent = self._folder_id(path[:-1], create=create) if path else "root"
        if parent is None:
            return None
        name = path[-1] if path else self._folder
        found = self._query(
            f"'{parent}' in parents and name='{name}' and mimeType='{self._FOLDER}'"
        )
        if not found and not create:
            return None
        folder = found[0] if found else self._create_folder(name, parent)
        self._folder_ids[key] = folder["id"]
        return folder["id"]

    def _create_folder(self, name: str, parent: str) -> dict[str, Any]:
        body = json.dumps({"name": name, "mimeType": self._FOLDER, "parents": [parent]}).encode()
        headers = {"Content-Type": "application/json"}
        return json.loads(self._request("POST", "/drive/v3/files?fields=id", body, headers).read())

    def make_folder(self, path: LockedPath) -> None:
        self._folder_id(path, create=True)

    # objects

    def find(self, path: LockedPath) -> list[StoredObject]:
        parent = self._folder_id(path[:-1])
        if parent is None:
            return []
        files = self._query(f"'{parent}' in parents and name='{path[-1]}'")
        return sorted(map(self._to_object, files), key=lambda item: item.created, reverse=True)

    def list_folder(self, path: LockedPath) -> list[tuple[str, StoredObject]]:
        parent = self._folder_id(path)
        if parent is None:
            return []
        files = self._query(f"'{parent}' in parents and mimeType!='{self._FOLDER}'")
        return [(file["name"], self._to_object(file)) for file in files]

    def walk(
        self,
        path: LockedPath,
        progress: Progress = ignore_progress,
        folders: dict[tuple[str, ...], str] | None = None,
    ) -> list[tuple[tuple[str, ...], StoredObject]]:
        top = self._folder_id(path)
        found: list[tuple[tuple[str, ...], StoredObject]] = []
        level: dict[str, tuple[str, ...]] = {top: ()} if top else {}
        while level:
            next_level: dict[str, tuple[str, ...]] = {}
            for files in self._pool.map(self._query, self._questions_for(list(level))):
                for file in files:
                    parent = level.get(file["parents"][0])
                    if parent is None:
                        continue
                    name = (*parent, file["name"])
                    if file["mimeType"] == self._FOLDER:
                        next_level[file["id"]] = name
                        self._folder_ids[(*path, *name)] = file["id"]
                        if folders is not None:
                            folders[name] = file["id"]
                    else:
                        found.append((name, self._to_object(file)))
                progress(len(found))
            level = next_level
        return found

    def _questions_for(self, folder_ids: list[str]) -> list[str]:
        """Asking for many folders at once is much faster than one by one."""
        size = self._FOLDERS_PER_QUESTION
        groups = (folder_ids[i : i + size] for i in range(0, len(folder_ids), size))
        return [f"({' or '.join(f"'{i}' in parents" for i in group)})" for group in groups]

    def read(
        self, object_id: str, start: int, end: int, stop: Callable[[], bool] = never
    ) -> Iterator[bytes]:
        response = self._request(
            "GET",
            f"/drive/v3/files/{object_id}?alt=media",
            headers={"Range": f"bytes={start}-{end - 1}"},
        )
        if response.status != 206:
            self._drop_connection()
            raise OSError("range not honoured")
        left = int(response.getheader("Content-Length") or end - start)
        try:
            while left:
                data = response.read(min(left, LOCKED_BLOCK_SIZE))
                if not data:
                    raise OSError("connection ended early")
                left -= len(data)
                yield data
                if left and stop():
                    break
        except http.client.HTTPException as error:
            raise OSError(type(error).__name__) from error
        finally:
            if left:  # The rest is not wanted, so this connection cannot be used again.
                self._drop_connection()

    def write(self, path: LockedPath, data: bytes) -> StoredObject:
        parent = self._folder_id(path[:-1], create=True)
        boundary = secrets.token_hex(12)
        description = json.dumps({"name": path[-1], "parents": [parent]})
        body = (
            f"--{boundary}\r\nContent-Type: application/json\r\n\r\n{description}\r\n"
            f"--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n"
        ).encode()
        body += data + f"\r\n--{boundary}--".encode()
        created = json.loads(
            self._request(
                "POST",
                "/upload/drive/v3/files?uploadType=multipart&fields=id",
                body,
                {"Content-Type": f"multipart/related; boundary={boundary}"},
            ).read()
        )
        path_of_new = f"/drive/v3/files/{created['id']}"
        return self._to_object(self._get_json(path_of_new, fields="id,size,md5Checksum"))

    def delete(self, object_id: str) -> None:
        with contextlib.suppress(MissingError):
            self._request("DELETE", f"/drive/v3/files/{object_id}").read()
        for path in [p for p, folder_id in self._folder_ids.items() if folder_id == object_id]:
            del self._folder_ids[path]

    # account

    def free_bytes(self) -> int | None:
        quota = self._get_json("/drive/v3/about", fields="storageQuota")["storageQuota"]
        if not quota.get("limit"):
            return None
        return max(0, int(quota["limit"]) - int(quota.get("usage", 0)))

    def account(self) -> str:
        user = self._get_json("/drive/v3/about", fields="user(emailAddress)")["user"]
        return user["emailAddress"].lower()

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


class LocalFolder:
    """The same calls on a local folder, which can behave like a slow line."""

    def __init__(self, root: str) -> None:
        self.root = root
        self.delay_seconds = 0.0
        self.bytes_per_second = 0.0
        self.pretended_free_bytes: int | None = None
        self.bytes_read = 0
        self._line_free_at = 0.0
        self._lock = threading.Lock()

    def _locate(self, path: LockedPath) -> str:
        return os.path.join(self.root, *path)

    @staticmethod
    def _describe(path: str) -> StoredObject:
        with open(path, "rb") as file:
            md5 = hashlib.md5(file.read(), usedforsecurity=False).hexdigest()
        return StoredObject(path, os.path.getsize(path), md5, f"{os.path.getmtime(path):020.6f}")

    def find(self, path: LockedPath) -> list[StoredObject]:
        file = self._locate(path)
        return [self._describe(file)] if os.path.isfile(file) else []

    def list_folder(self, path: LockedPath) -> list[tuple[str, StoredObject]]:
        folder = self._locate(path)
        if not os.path.isdir(folder):
            return []
        with os.scandir(folder) as entries:
            return [(e.name, self._describe(e.path)) for e in entries if e.is_file()]

    def walk(
        self,
        path: LockedPath,
        progress: Progress = ignore_progress,
        folders: dict[tuple[str, ...], str] | None = None,
    ) -> list[tuple[tuple[str, ...], StoredObject]]:
        top = self._locate(path)
        found = []
        for folder, folder_names, file_names in os.walk(top):
            for name in folder_names if folders is not None else ():
                full = os.path.join(folder, name)
                folders[tuple(os.path.relpath(full, top).split(os.sep))] = full  # type: ignore[index]
            for name in file_names:
                full = os.path.join(folder, name)
                key = tuple(os.path.relpath(full, top).split(os.sep))
                found.append((key, self._describe(full)))
            progress(len(found))
        return found

    def read(
        self, object_id: str, start: int, end: int, stop: Callable[[], bool] = never
    ) -> Iterator[bytes]:
        if not os.path.isfile(object_id):
            raise MissingError(object_id)
        time.sleep(self.delay_seconds)
        with open(object_id, "rb") as file:
            file.seek(start)
            left = min(end, os.path.getsize(object_id)) - start
            while left > 0:
                data = file.read(min(left, LOCKED_BLOCK_SIZE))
                left -= len(data)
                self._wait_for_line(len(data))
                self.bytes_read += len(data)
                yield data
                if stop():
                    return

    def _wait_for_line(self, size: int) -> None:
        """All readers share one line."""
        if not self.bytes_per_second:
            return
        with self._lock:
            self._line_free_at = max(self._line_free_at, time.time()) + size / self.bytes_per_second
            wait = self._line_free_at - time.time()
        time.sleep(max(0, wait))

    def write(self, path: LockedPath, data: bytes) -> StoredObject:
        file = self._locate(path)
        os.makedirs(os.path.dirname(file), exist_ok=True)
        with open(file, "wb") as output:
            output.write(data)
        return self._describe(file)

    def make_folder(self, path: LockedPath) -> None:
        os.makedirs(self._locate(path), exist_ok=True)

    def delete(self, object_id: str) -> None:
        if os.path.isdir(object_id):
            os.rmdir(object_id)
        elif os.path.exists(object_id):
            os.remove(object_id)

    def free_bytes(self) -> int | None:
        return self.pretended_free_bytes

    def close(self) -> None:
        pass
