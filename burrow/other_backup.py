"""Lists a backup that another computer makes, and compares it with the files here."""

import json
import os
import subprocess
import unicodedata
from typing import Any

from .file_tree import FileRecord, FileState, FileTree
from .messages import BurrowError
from .settings import OtherBackup
from .windows import start_process

_TIMEOUT = 120


def read_other_backup(backup: OtherBackup) -> FileTree:
    try:
        process = start_process(list(backup.command))
        output, errors = process.communicate(timeout=_TIMEOUT)
        snapshots = json.loads(output or b"[]")
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise BurrowError(
            "The other backup could not be reached ({detail}).", detail=type(error).__name__
        ) from error
    if process.returncode:
        detail = " ".join(errors.decode("utf-8", "replace").split())[-220:]
        raise BurrowError("The other backup could not be reached ({detail}).", detail=detail)
    return FileTree(_compare(backup, snapshots))


def _compare(backup: OtherBackup, snapshots: list[dict[str, Any]]) -> dict[str, FileRecord]:
    is_connected = os.path.exists(backup.folder_here)
    sizes_here: dict[str, dict[str, int]] = {}
    records: dict[str, FileRecord] = {}
    for snapshot in reversed(snapshots):  # The newest copy of a file comes first.
        for match in snapshot.get("matches") or ():
            # Macs write "é" as two characters, Windows as one.
            path = unicodedata.normalize("NFC", match["path"].removeprefix(backup.folder_there))
            path = f"/{path.lstrip('/')}"
            if match.get("type") != "file" or path in records:
                continue
            folder, name = os.path.split(
                os.path.join(backup.folder_here, path[1:].replace("/", "\\"))
            )
            if folder not in sizes_here:
                sizes_here[folder] = _list_sizes(folder)
            size = match.get("size", 0)
            state = _state_of(sizes_here[folder].get(name), size, is_connected)
            records[path] = FileRecord(size, match["mtime"][:19], state, verified=True)
    return records


def _state_of(size_here: int | None, size: int, is_connected: bool) -> FileState:
    if not is_connected:
        return FileState.UNKNOWN
    if size_here is None:
        return FileState.CLOUD
    return FileState.BOTH if size_here == size else FileState.CHANGED


def _list_sizes(folder: str) -> dict[str, int]:
    try:
        with os.scandir(folder) as entries:
            return {unicodedata.normalize("NFC", e.name): e.stat().st_size for e in entries}
    except OSError:
        return {}
