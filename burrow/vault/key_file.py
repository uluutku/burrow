"""The key file: the state of the vault, locked with a key made from the password."""

import json
import os
import secrets
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .state import VaultState

_MAGIC = b"BURROW1"
_SALT_SIZE = 16
_NONCE_SIZE = 12


class WrongPasswordError(Exception):
    pass


@dataclass(frozen=True)
class PasswordKey:
    """Slow to make, so it is made once per unlock and kept while the vault is open."""

    key: bytes
    salt: bytes

    @classmethod
    def from_password(cls, password: str, salt: bytes | None = None) -> "PasswordKey":
        salt = salt or secrets.token_bytes(_SALT_SIZE)
        return cls(Scrypt(salt=salt, length=32, n=2**17, r=8, p=1).derive(password.encode()), salt)


def write_key_file(path: str, key: PasswordKey, state: VaultState) -> None:
    nonce = secrets.token_bytes(_NONCE_SIZE)
    content = json.dumps(state.to_json()).encode()
    locked = AESGCM(key.key).encrypt(nonce, content, _MAGIC)
    # Unique, because two threads may save at the same moment.
    temporary = f"{path}.{secrets.token_hex(4)}.new"
    with open(temporary, "wb") as file:
        file.write(_MAGIC + key.salt + nonce + locked)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, path)


def read_key_file(path: str, password: str) -> tuple[PasswordKey, VaultState]:
    with open(path, "rb") as file:
        data = file.read()
    if not data.startswith(_MAGIC):
        raise ValueError("not a key file")
    body = data[len(_MAGIC) :]
    salt, body = body[:_SALT_SIZE], body[_SALT_SIZE:]
    key = PasswordKey.from_password(password, salt)
    try:
        content = AESGCM(key.key).decrypt(body[:_NONCE_SIZE], body[_NONCE_SIZE:], _MAGIC)
    except InvalidTag as error:
        raise WrongPasswordError from error
    return key, VaultState.from_json(json.loads(content))
