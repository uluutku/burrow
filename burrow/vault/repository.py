"""Reads the restic repository directly, without starting restic or rclone.

This is for everything that has to be quick: the list of names, the check right after an upload, and
playing a video from any position. Writing stays with restic, so the vault can always be opened with
restic and rclone alone. Everything read here is authenticated by both locks, and every part of a
file is compared with its SHA-256.
"""

import base64
import hashlib
import io
import json
import os
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from typing import IO, Any, NamedTuple

import zstandard

from ..files import read_bytes, write_whole
from ..messages import DamagedError, MissingError
from ..paths import folder_of
from .packs import PackRecord, PackRegistry
from .part_map import PartMap, Place
from .rclone_crypt import (
    BLOCK_SIZE,
    HEADER_SIZE,
    LOCKED_BLOCK_SIZE,
    MAGIC,
    NONCE_SIZE,
    RcloneCrypt,
    locked_size,
    locked_span,
)
from .restic_crypto import OVERHEAD, ResticKey, open_key_file, read_json
from .state import VaultState
from .storage import Progress, Storage, StoredObject, ignore_progress, never

_RECENT_INDEXES = 6
_LARGEST_READ = 32 * 1024**2


class FileNode(NamedTuple):
    """A file in a snapshot."""

    path: str
    size: int
    modified: str
    part_ids: Sequence[str]


class Repository:
    def __init__(
        self, state: VaultState, storage: Storage, cache_folder: str, packs: PackRegistry
    ) -> None:
        self.storage = storage
        self.packs = packs
        self.crypt = RcloneCrypt(state.keys.crypt_password, state.keys.crypt_salt)
        self._state = state
        self._folder = state.location.repository
        self._cache_folder = cache_folder
        self._unlock_lock = threading.Lock()
        self._master_key: ResticKey | None = None
        self._id = ""

        # An index says which part is in which pack. A full vault has millions of parts, so indexes
        # are read from the newest on and only as far as needed.
        self._index_lock = threading.RLock()
        self._index_order: list[str] = []
        self._indexes_read: set[str] = set()
        self._recent_indexes: OrderedDict[str, list[tuple[str, Place]]] = OrderedDict()
        self._tree_places: dict[str, Place] = {}

    # ---------------------------------------------------------------- objects behind the outer lock

    def path_of(self, name: str) -> str:
        """The path of something in the repository, below the folder of the vault."""
        return f"{self._folder}/{name}"

    def lock_path(self, path: str) -> list[str]:
        return self.crypt.lock_path(path)

    def get(self, path: str) -> bytes:
        found = self.storage.find(self.lock_path(path))
        if not found:
            raise MissingError(path)
        return self.open_object(found[0])

    def open_object(self, item: StoredObject) -> bytes:
        return self.crypt.open_object(b"".join(self.storage.read(item.id, 0, item.size)))

    def put(self, path: str, data: bytes) -> StoredObject:
        """Writes a small object. The cloud must report the MD5 of exactly these bytes."""
        nonce = secrets.token_bytes(NONCE_SIZE)
        locked = b"".join(self.crypt.lock_content(io.BytesIO(data), nonce))
        expected = hashlib.md5(locked, usedforsecurity=False).hexdigest()
        for _ in range(3):
            written = self.storage.write(self.lock_path(path), locked)
            if written.size == len(locked) and written.md5 == expected:
                return written
            self.storage.delete(written.id)
        raise DamagedError(path)

    def list_folder(self, path: str) -> list[tuple[str, StoredObject]]:
        """Plain names and objects. What was not locked with these keys is left out."""
        listed = self.storage.list_folder(self.lock_path(path))
        opened = ((self.crypt.open_name(name), item) for name, item in listed)
        return [(name, item) for name, item in opened if name]

    # ---------------------------------------------------------------- the inner lock

    @property
    def master_key(self) -> ResticKey:
        with self._unlock_lock:
            if not self._master_key:
                self._master_key = self._find_master_key()
                config = self._master_key.open(self.repository_file("config"))
                self._id = read_json(config)["id"]
            return self._master_key

    def _find_master_key(self) -> ResticKey:
        if "config" not in self._state.repository_files:
            self._keep_repository_file("config")
        if not self._key_names():
            for name, _ in self.list_folder(self.path_of("keys")):
                self._keep_repository_file(f"keys/{name}")
        for name in self._key_names():
            try:
                return open_key_file(self.repository_file(name), self._state.keys.restic)
            except DamagedError:
                continue
        raise DamagedError("key")

    def _key_names(self) -> list[str]:
        return [name for name in self._state.repository_files if name.startswith("keys/")]

    def _keep_repository_file(self, name: str) -> None:
        content = base64.b64encode(self.get(self.path_of(name))).decode()
        self._state.repository_files = {**self._state.repository_files, name: content}

    def repository_file(self, name: str) -> bytes:
        return base64.b64decode(self._state.repository_files[name])

    def repository_files(self) -> dict[str, bytes]:
        """The config and key files, which never change."""
        _ = self.master_key
        return {name: self.repository_file(name) for name in self._state.repository_files}

    def open_part(self, locked: bytes, sha256: bytes, plain_length: int) -> bytes:
        """Opens one part of a file and compares it with its SHA-256."""
        plain = self.master_key.open(locked)
        if len(plain) != plain_length:
            try:
                plain = zstandard.ZstdDecompressor().decompress(plain, max_output_size=plain_length)
            except zstandard.ZstdError as error:
                raise DamagedError("part") from error
        if hashlib.sha256(plain).digest() != sha256:
            raise DamagedError("part")
        return plain

    # ---------------------------------------------------------------- snapshots and indexes

    def _cached(self, kind: str, name: str) -> str:
        """Where restic keeps its own copy of a file. It is still locked with restic's key."""
        return os.path.join(self._cache_folder, self._id, kind, name[:2], name)

    def read_file(self, kind: str, name: str) -> Any:
        """The content of an index or snapshot, from restic's cache if it is intact there."""
        key = self.master_key
        cached = self._cached(kind, name)
        try:
            data = read_bytes(cached)
        except OSError:
            data = b""
        if hashlib.sha256(data).hexdigest() != name:
            data = self.get(self.path_of(f"{kind}/{name}"))
            if hashlib.sha256(data).hexdigest() != name:
                raise DamagedError(kind)
            if os.path.isdir(os.path.join(self._cache_folder, self._id)):
                write_whole(cached, data)
        return read_json(key.open(data))

    def snapshot_ids(self) -> list[str]:
        return [name for name, _ in self.list_folder(self.path_of("snapshots"))]

    def index_ids(self) -> list[str]:
        """Asked for afresh, the newest first."""
        listed = self.list_folder(self.path_of("index"))
        listed.sort(key=lambda item: item[1].created, reverse=True)
        self._index_order = [name for name, _ in listed]
        return self._index_order

    def forget_indexes(self) -> None:
        """After a clean-up, nothing that was read before may be trusted."""
        with self._index_lock:
            self._index_order = []
            self._indexes_read.clear()
            self._recent_indexes.clear()
            self._tree_places.clear()

    def read_index(self, index_id: str) -> list[tuple[str, Place]]:
        """Parts of files with their places. Places of folder lists are noted on the way."""
        with self._index_lock:
            if index_id in self._recent_indexes:
                self._recent_indexes.move_to_end(index_id)
                return self._recent_indexes[index_id]
            parts = []
            for pack in self.read_file("index", index_id)["packs"]:
                for blob in pack["blobs"]:
                    plain_length = blob.get("uncompressed_length") or blob["length"] - OVERHEAD
                    place = Place(pack["id"], blob["offset"], blob["length"], plain_length)
                    if blob["type"] == "tree":
                        self._tree_places[blob["id"]] = place
                    else:
                        parts.append((blob["id"], place))
            self._indexes_read.add(index_id)
            self._recent_indexes[index_id] = parts
            while len(self._recent_indexes) > _RECENT_INDEXES:
                self._recent_indexes.popitem(last=False)
            return parts

    def read_all_indexes(self) -> dict[str, Place]:
        """Reads every index afresh and returns the places of all folder lists."""
        self.forget_indexes()
        for index_id in self.index_ids():
            self.read_index(index_id)
        return dict(self._tree_places)

    def tree_packs(self) -> set[str]:
        return {place.pack for place in self._tree_places.values()}

    def places_of(
        self, part_ids: Iterable[str], progress: Progress = ignore_progress
    ) -> dict[str, Place]:
        wanted = set(part_ids)
        with self._index_lock:
            places = self._search(self._index_order, wanted, progress)
            if len(places) < len(wanted):  # Written after the list of indexes was read.
                places |= self._search(self.index_ids(), wanted - places.keys(), progress)
        if len(places) < len(wanted):
            raise MissingError(f"{len(wanted) - len(places)} parts")
        return places

    def known_places_of(self, part_ids: Iterable[str]) -> dict[str, Place]:
        """Places of those parts that are in the vault."""
        with self._index_lock:
            return self._search(self.index_ids(), set(part_ids), ignore_progress)

    def _search(
        self, index_ids: Iterable[str], wanted: Collection[str], progress: Progress
    ) -> dict[str, Place]:
        places: dict[str, Place] = {}
        for count, index_id in enumerate(index_ids, 1):
            if len(places) == len(wanted):
                break
            for part_id, place in self.read_index(index_id):
                if part_id in wanted:
                    places[part_id] = place
            progress(count)
        return places

    # ---------------------------------------------------------------- folders and files

    def read_folder(self, tree_id: str) -> list[dict[str, Any]]:
        place = self._place_of_tree(tree_id)
        end = place.offset + place.length
        sha256 = bytes.fromhex(tree_id)
        try:
            with open(self._cached("data", place.pack), "rb") as file:
                file.seek(place.offset)
                plain = self.open_part(file.read(place.length), sha256, place.plain_length)
        except (OSError, DamagedError):
            locked = self.read_range(place.pack, place.offset, end)
            plain = self.open_part(locked, sha256, place.plain_length)
        return json.loads(plain)["nodes"] or []

    def _place_of_tree(self, tree_id: str) -> Place:
        with self._index_lock:
            for index_ids in (self._index_order, None):
                for index_id in index_ids if index_ids is not None else self.index_ids():
                    if tree_id in self._tree_places:
                        return self._tree_places[tree_id]
                    if index_id not in self._indexes_read:
                        self.read_index(index_id)
                if tree_id in self._tree_places:
                    return self._tree_places[tree_id]
            raise MissingError("tree")

    def files_in(
        self,
        snapshot_id: str,
        progress: Progress = ignore_progress,
        only: Collection[str] | None = None,
    ) -> Iterator[FileNode]:
        """Every file in a snapshot, or just the ones in ``only``."""
        needed_folders = _folders_above(only) if only is not None else None
        waiting = [("", self.read_file("snapshots", snapshot_id)["tree"])]
        count = 0
        while waiting:
            folder, tree_id = waiting.pop()
            for node in self.read_folder(tree_id):
                path = f"{folder}/{node['name']}"
                if node["type"] == "dir":
                    if needed_folders is None or path in needed_folders:
                        waiting.append((path, node["subtree"]))
                elif node["type"] == "file" and (only is None or path in only):
                    count += 1
                    if count % 500 == 0:
                        progress(count)
                    yield file_node(path, node)

    # ---------------------------------------------------------------- packs

    def _locate_pack(self, pack: str) -> tuple[PackRecord, bytes]:
        """Object id and nonce of a pack: noted at upload time, otherwise asked for."""
        record = self.packs.get(pack)
        if not record or not record.object_id:
            record = self.ask_for_pack(pack)
        elif not record.nonce:
            record = record._replace(nonce=self._read_nonce(record.object_id))
            self.packs.set(pack, record)
        return record, bytes.fromhex(record.nonce)

    def ask_for_pack(self, pack: str) -> PackRecord:
        found = self.storage.find(self.lock_path(self.path_of(f"data/{pack[:2]}/{pack}")))
        if not found:
            raise MissingError(pack)
        noted = self.packs.get(pack)
        # The hash noted at upload time stays, or a later change would go unnoticed.
        md5 = noted.md5 if noted else found[0].md5
        record = PackRecord(found[0].size, md5, found[0].id, self._read_nonce(found[0].id))
        self.packs.set(pack, record)
        return record

    def _read_nonce(self, object_id: str) -> str:
        header = b"".join(self.storage.read(object_id, 0, HEADER_SIZE))
        if not header.startswith(MAGIC) or len(header) != HEADER_SIZE:
            raise DamagedError("header")
        return header[len(MAGIC) :].hex()

    def read_range(self, pack: str, start: int, end: int) -> bytes:
        return b"".join(self.stream_range(pack, start, end))

    def stream_range(
        self, pack: str, start: int, end: int, stop: Callable[[], bool] = never
    ) -> Iterator[bytes]:
        """The bytes of a pack with the outer lock opened, as they arrive."""
        record, nonce = self._locate_pack(pack)
        locked_start, locked_end = locked_span(start, end)
        block = start // BLOCK_SIZE
        locked = b""

        def opened(data: bytes) -> bytes:
            block_start = block * BLOCK_SIZE
            plain = self.crypt.open_blocks(data, nonce, block)
            return plain[max(start - block_start, 0) : end - block_start]

        arriving = self.storage.read(
            record.object_id, locked_start, min(locked_end, record.size), stop
        )
        for data in arriving:
            locked += data
            while len(locked) >= LOCKED_BLOCK_SIZE:
                yield opened(locked[:LOCKED_BLOCK_SIZE])
                locked = locked[LOCKED_BLOCK_SIZE:]
                block += 1
        if locked and block * BLOCK_SIZE < end and not stop():
            yield opened(locked)

    def map_parts(
        self, part_ids: Sequence[str], places: Mapping[str, Place] | None = None
    ) -> PartMap:
        return PartMap.from_places(part_ids, places or self.places_of(part_ids))

    def read_content(
        self,
        part_ids: Sequence[str],
        places: Mapping[str, Place],
        stop: Callable[[], bool] = never,
    ) -> Iterator[bytes]:
        """The plain parts of a file. What lies side by side in a pack is fetched at once."""
        position = 0
        while position < len(part_ids) and not stop():
            pack, start, length, _ = places[part_ids[position]]
            end, after = start + length, position + 1
            while after < len(part_ids) and end - start < _LARGEST_READ:
                following = places[part_ids[after]]
                if following.pack != pack or following.offset != end:
                    break
                end += following.length
                after += 1
            locked = b"".join(self.stream_range(pack, start, end, stop))
            if stop():
                return
            for part_id in part_ids[position:after]:
                place = places[part_id]
                offset = place.offset - start
                yield self.open_part(
                    locked[offset : offset + place.length],
                    bytes.fromhex(part_id),
                    place.plain_length,
                )
            position = after

    def confirm_upload(self, kind: str, name: str, sent: IO[bytes]) -> str | None:
        """Does the cloud report the size and MD5 that the locked object must have?

        Returns an empty text when it does, the reason when it does not, and None when no answer is
        possible. Only the header of the object is downloaded.
        """
        path = f"data/{name[:2]}/{name}" if kind == "data" else f"{kind}/{name}"
        try:
            stored = self._find_patiently(self.path_of(path))
            for item in stored:
                size = sent.seek(0, os.SEEK_END)
                if item.size != locked_size(size):
                    continue
                nonce = self._read_nonce(item.id)
                if self._md5_when_locked(sent, bytes.fromhex(nonce)) == item.md5:
                    if kind == "data":
                        self.packs.set(name, PackRecord(item.size, item.md5, item.id, nonce))
                    return ""
            return "hash or size differs" if stored else None
        except (OSError, MissingError, KeyError, ValueError):
            return None
        except DamagedError:
            return "header damaged"

    def _find_patiently(self, path: str) -> list[StoredObject]:
        """A listing can lag a moment behind an upload."""
        for attempt in range(4):
            found = self.storage.find(self.lock_path(path))
            if found:
                return found
            time.sleep(0.5 * (attempt + 1))
        return []

    def _md5_when_locked(self, file: IO[bytes], nonce: bytes) -> str:
        file.seek(0)
        md5 = hashlib.md5(usedforsecurity=False)
        for block in self.crypt.lock_content(file, nonce):
            md5.update(block)
        return md5.hexdigest()


def file_node(path: str, node: dict[str, Any]) -> FileNode:
    return FileNode(path, node.get("size", 0), node["mtime"][:19], node.get("content") or [])


def _folders_above(paths: Iterable[str]) -> set[str]:
    folders: set[str] = set()
    for path in paths:
        folder = folder_of(path)
        while folder and folder not in folders:
            folders.add(folder)
            folder = folder_of(folder)
    return folders
