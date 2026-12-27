"""The outer lock, compatible with ``rclone crypt``.

Content is XSalsa20-Poly1305 in blocks of 64 KB, names are AES-EME with base32 encoding.
https://rclone.org/crypt/#file-formats
"""

import base64
import itertools
from collections.abc import Callable, Iterator
from typing import IO

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from nacl.bindings import crypto_secretbox, crypto_secretbox_open
from nacl.exceptions import CryptoError

from ..messages import DamagedError

MAGIC = b"RCLONE\0\0"
NONCE_SIZE = 24
HEADER_SIZE = len(MAGIC) + NONCE_SIZE
BLOCK_SIZE = 64 * 1024
TAG_SIZE = 16
LOCKED_BLOCK_SIZE = BLOCK_SIZE + TAG_SIZE

_AES_BLOCK = 16
_LONGEST_NAME_IN_BLOCKS = 128


def locked_size(size: int) -> int:
    blocks = -(-size // BLOCK_SIZE)
    return HEADER_SIZE + size + blocks * TAG_SIZE


def locked_span(start: int, end: int) -> tuple[int, int]:
    """Where the blocks that hold the plain bytes ``start..end`` lie in the locked object."""
    first, after_last = start // BLOCK_SIZE, -(-end // BLOCK_SIZE)
    return (
        HEADER_SIZE + first * LOCKED_BLOCK_SIZE,
        HEADER_SIZE + after_last * LOCKED_BLOCK_SIZE,
    )


class RcloneCrypt:
    def __init__(self, password: str, salt: str) -> None:
        keys = Scrypt(salt=salt.encode(), length=80, n=16384, r=8, p=1).derive(password.encode())
        self._content_key, name_key, self._name_tweak = keys[:32], keys[32:64], keys[64:80]
        cipher = Cipher(algorithms.AES(name_key), modes.ECB())  # noqa: S305 - EME is built on it
        self._encrypt_block = cipher.encryptor().update
        self._decrypt_block = cipher.decryptor().update
        self._masks = [_double(self._encrypt_block(bytes(_AES_BLOCK)))]
        while len(self._masks) < _LONGEST_NAME_IN_BLOCKS:
            self._masks.append(_double(self._masks[-1]))
        self._locked_names: dict[str, str] = {}

    # names

    def lock_name(self, name: str) -> str:
        if name not in self._locked_names:
            data = name.encode()
            padding = _AES_BLOCK - len(data) % _AES_BLOCK
            locked = self._eme(data + bytes([padding]) * padding, self._encrypt_block)
            encoded = base64.b32hexencode(locked).decode().rstrip("=").lower()
            self._locked_names[name] = encoded
        return self._locked_names[name]

    def lock_path(self, path: str) -> list[str]:
        return [self.lock_name(part) for part in path.split("/")]

    def open_name(self, locked: str) -> str | None:
        """The plain name, None for a name that was not locked with these keys."""
        try:
            data = base64.b32hexdecode(locked.upper() + "=" * (-len(locked) % 8))
            plain = self._eme(data, self._decrypt_block)
            return plain[: -plain[-1]].decode()
        except (ValueError, IndexError):
            return None

    def _eme(self, data: bytes, aes: Callable[[bytes], bytes]) -> bytes:
        """ECB-Mix-ECB, a wide-block mode by Halevi and Rogaway."""
        blocks = [data[i : i + _AES_BLOCK] for i in range(0, len(data), _AES_BLOCK)]
        mixed = [aes(_xor(b, mask)) for b, mask in zip(blocks, self._masks, strict=False)]
        total = self._name_tweak
        for block in mixed:
            total = _xor(total, block)
        encrypted_total = aes(total)
        mask = _xor(total, encrypted_total)
        first = _xor(encrypted_total, self._name_tweak)
        rest = []
        for block in mixed[1:]:
            mask = _double(mask)
            rest.append(_xor(block, mask))
            first = _xor(first, rest[-1])
        return b"".join(
            _xor(aes(b), mask) for b, mask in zip([first, *rest], self._masks, strict=False)
        )

    # content

    def lock_content(self, file: IO[bytes], nonce: bytes) -> Iterator[bytes]:
        yield MAGIC + nonce
        for index in itertools.count():
            block = file.read(BLOCK_SIZE)
            if not block:
                return
            yield crypto_secretbox(block, _block_nonce(nonce, index), self._content_key)

    def open_blocks(self, data: bytes | memoryview, nonce: bytes, first_block: int = 0) -> bytes:
        starts = range(0, len(data), LOCKED_BLOCK_SIZE)
        try:
            return b"".join(
                crypto_secretbox_open(
                    bytes(data[start : start + LOCKED_BLOCK_SIZE]),
                    _block_nonce(nonce, index),
                    self._content_key,
                )
                for index, start in enumerate(starts, first_block)
            )
        except (CryptoError, ValueError, TypeError) as error:
            raise DamagedError("outer lock") from error

    def open_object(self, data: bytes) -> bytes:
        if data[: len(MAGIC)] != MAGIC or len(data) < HEADER_SIZE:
            raise DamagedError("header")
        nonce = data[len(MAGIC) : HEADER_SIZE]
        return self.open_blocks(memoryview(data)[HEADER_SIZE:], nonce)


def _xor(a: bytes, b: bytes) -> bytes:
    number = int.from_bytes(a, "little") ^ int.from_bytes(b, "little")
    return number.to_bytes(_AES_BLOCK, "little")


def _double(block: bytes) -> bytes:
    """Multiplication by two in the field of 2^128 elements."""
    number = int.from_bytes(block, "little") << 1
    overflow = number >> 128
    return ((number & (1 << 128) - 1) ^ (0x87 if overflow else 0)).to_bytes(_AES_BLOCK, "little")


def _block_nonce(nonce: bytes, index: int) -> bytes:
    number = (int.from_bytes(nonce, "little") + index) % (1 << 8 * NONCE_SIZE)
    return number.to_bytes(NONCE_SIZE, "little")
