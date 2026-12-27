"""The numbers NTFS gave to uploaded files. They find a file again after a move on its disk."""

import json
import os
from collections.abc import Iterable

from .paths import to_windows
from .vault.extras import Extras, Kind


class FileIds:
    # For files that were in the vault before this computer began to note the numbers.
    FIRST = "first"

    def __init__(self, extras: Extras) -> None:
        self._extras = extras

    def note(self, snapshot: str, ids: dict[str, int]) -> None:
        if ids:
            data = json.dumps(ids, ensure_ascii=False).encode()
            self._extras.write(Kind.FILE_IDS, snapshot, data)

    def read(self, snapshot: str) -> dict[str, int]:
        return json.loads(self._extras.read(Kind.FILE_IDS, snapshot) or b"{}")

    def note_files(self, paths: Iterable[str]) -> None:
        ids = {}
        for path in paths:
            try:
                ids[path] = os.stat(to_windows(path)).st_ino
            except OSError:
                continue
        self.note(self.FIRST, ids)

    def read_all(self) -> dict[str, int]:
        """Later notes win over earlier ones."""
        names = self._extras.names(Kind.FILE_IDS)
        names.sort(key=lambda name: os.path.getmtime(self._extras.path(Kind.FILE_IDS, name)))
        ids: dict[str, int] = {}
        for name in names:
            data = self._extras.read(Kind.FILE_IDS, name)
            if data:
                ids.update(json.loads(data))
        return ids
