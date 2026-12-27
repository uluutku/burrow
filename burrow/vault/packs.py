"""What Google reported for every pack right after its upload, to notice a later change or loss."""

import json
import threading
from collections.abc import Iterable
from typing import NamedTuple

from ..files import read_bytes, write_whole


class PackRecord(NamedTuple):
    size: int
    md5: str
    object_id: str
    nonce: str = ""  # Needed to read from the middle of the pack; empty until it was asked for.


class PackRegistry:
    """Ids and hashes of locked pieces are nothing secret, so this file is not sealed."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._records: dict[str, PackRecord] = {}
        try:
            stored = json.loads(read_bytes(path))
            self._records = {pack: PackRecord(*record) for pack, record in stored.items()}
        except (OSError, ValueError, TypeError):
            pass  # Everything in it can be asked for again.

    def __len__(self) -> int:
        return len(self._records)

    def get(self, pack: str) -> PackRecord | None:
        return self._records.get(pack)

    def set(self, pack: str, record: PackRecord) -> None:
        with self._lock:
            self._records[pack] = record

    def add_missing(self, records: dict[str, PackRecord]) -> None:
        with self._lock:
            self._records = {**records, **self._records}

    def snapshot(self) -> dict[str, PackRecord]:
        with self._lock:
            return dict(self._records)

    def forget(self, packs: Iterable[str]) -> None:
        with self._lock:
            for pack in packs:
                self._records.pop(pack, None)

    def save(self) -> None:
        write_whole(self._path, json.dumps(self.snapshot()).encode())
