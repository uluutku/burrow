"""Small files of Burrow's own: lists of names, positions of video parts and preview pictures.

They are sealed with a key made from the keys of both locks, so they are safe on this computer and
in the cloud. All of them can be rebuilt from the repository.
"""

import hashlib
import hmac
import json
import secrets
import struct
from collections.abc import Sequence

import zstandard
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..messages import DamagedError
from .state import VaultKeys

_MAGIC = b"BRW1"
_NONCE_SIZE = 12


class Sealer:
    def __init__(self, keys: VaultKeys) -> None:
        # The keys are random already, so there is nothing to slow down with a high cost here.
        material = (keys.restic + keys.crypt_password + keys.crypt_salt).encode()
        self._secret = hashlib.scrypt(material, salt=b"burrow-sealed", n=2, r=8, p=1, dklen=32)

    def seal(self, data: bytes) -> bytes:
        nonce = secrets.token_bytes(_NONCE_SIZE)
        compressed = zstandard.compress(data, 6)
        return _MAGIC + nonce + AESGCM(self._secret).encrypt(nonce, compressed, _MAGIC)

    def unseal(self, sealed: bytes) -> bytes:
        body = sealed[len(_MAGIC) :]
        try:
            compressed = AESGCM(self._secret).decrypt(
                body[:_NONCE_SIZE], body[_NONCE_SIZE:], sealed[: len(_MAGIC)]
            )
            return zstandard.ZstdDecompressor().decompress(compressed)
        except (InvalidTag, ValueError, zstandard.ZstdError) as error:
            raise DamagedError("sealed file") from error

    def content_key(self, part_ids: Sequence[str]) -> str:
        """A name for a file's content. It says nothing to anyone without the keys."""
        content = "".join(part_ids).encode()
        return hmac.new(self._secret, content, "sha256").hexdigest()[:32]


def bundle(items: dict[str, bytes]) -> bytes:
    """Puts several small files into one."""
    header = json.dumps([[name, len(data)] for name, data in items.items()]).encode()
    return struct.pack("<I", len(header)) + header + b"".join(items.values())


def unbundle(data: bytes) -> dict[str, bytes]:
    try:
        position = 4 + struct.unpack_from("<I", data)[0]
        items = {}
        for name, length in json.loads(data[4:position]):
            items[name] = data[position : position + length]
            position += length
        return items
    except (struct.error, ValueError) as error:
        raise DamagedError("bundle") from error
