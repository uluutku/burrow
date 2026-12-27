"""The inner lock, compatible with restic: AES-256-CTR with a Poly1305-AES tag.

https://restic.readthedocs.io/en/stable/100_references.html#keys-encryption-and-mac
"""

import base64
import json
import secrets
from dataclasses import dataclass
from typing import Any

import zstandard
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from cryptography.hazmat.primitives.poly1305 import Poly1305

from ..messages import DamagedError

NONCE_SIZE = 16
TAG_SIZE = 16
OVERHEAD = NONCE_SIZE + TAG_SIZE

_COMPRESSED = b"\x02"


@dataclass(frozen=True)
class ResticKey:
    encryption: bytes
    mac_k: bytes
    mac_r: bytes

    def open(self, data: bytes) -> bytes:
        nonce, content, tag = data[:NONCE_SIZE], data[NONCE_SIZE:-TAG_SIZE], data[-TAG_SIZE:]
        try:
            Poly1305.verify_tag(self._one_time_key(nonce), content, tag)
        except (InvalidSignature, ValueError) as error:
            raise DamagedError("inner lock") from error
        return self._apply_keystream(nonce, content)

    def lock(self, plain: bytes) -> bytes:
        nonce = secrets.token_bytes(NONCE_SIZE)
        content = self._apply_keystream(nonce, plain)
        return nonce + content + Poly1305.generate_tag(self._one_time_key(nonce), content)

    def _one_time_key(self, nonce: bytes) -> bytes:
        aes = Cipher(algorithms.AES(self.mac_k), modes.ECB()).encryptor()  # noqa: S305 - one block
        return self.mac_r + aes.update(nonce)

    def _apply_keystream(self, nonce: bytes, data: bytes) -> bytes:
        return Cipher(algorithms.AES(self.encryption), modes.CTR(nonce)).encryptor().update(data)


def open_key_file(key_file: bytes, password: str) -> ResticKey:
    """The master key out of one of the files in ``keys/``."""
    fields = json.loads(key_file)
    scrypt = Scrypt(
        salt=base64.b64decode(fields["salt"]),
        length=64,
        n=fields["N"],
        r=fields["r"],
        p=fields["p"],
    )
    derived = scrypt.derive(password.encode())
    file_key = ResticKey(derived[:32], derived[32:48], derived[48:])
    master = json.loads(file_key.open(base64.b64decode(fields["data"])))
    return ResticKey(
        base64.b64decode(master["encrypt"]),
        base64.b64decode(master["mac"]["k"]),
        base64.b64decode(master["mac"]["r"]),
    )


def read_json(plain: bytes) -> Any:
    """Contents of an index, snapshot or config file, which may be compressed."""
    if plain[:1] == _COMPRESSED:
        plain = zstandard.ZstdDecompressor().decompressobj().decompress(plain[1:])
    return json.loads(plain)
