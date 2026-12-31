"""Writing files so that a crash never leaves half of one behind."""

import contextlib
import os
import secrets


def write_whole(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f"{path}.{secrets.token_hex(4)}.new"
    with open(temporary, "wb") as file:
        file.write(data)
    os.replace(temporary, path)


def read_bytes(path: str) -> bytes:
    with open(path, "rb") as file:
        return file.read()


def remove_if_there(path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(path)


def size_of(path: str) -> int:
    """-1 if there is no such file."""
    try:
        return os.path.getsize(path)
    except OSError:
        return -1
