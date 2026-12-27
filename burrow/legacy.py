"""Opens vaults that were made with Kasa, the first version of this program.

Nothing in the cloud is renamed. The old key file is only read, so the old program keeps working.
"""

import json
import os
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .files import read_bytes
from .finder import BUFFER_FOLDER_NAME
from .vault.key_file import PasswordKey, WrongPasswordError
from .vault.state import Preferences, VaultKeys, VaultLocation, VaultState

LOCATION = VaultLocation(folder="Kasa", repository="depo")
# The old folder for sealed files beside the repository. Burrow makes its own.
EXTRAS_FOLDER = "ek"

_MAGIC = b"KASA1"
_SALT_END = len(_MAGIC) + 16
_NONCE_END = _SALT_END + 12


def key_file_path() -> str:
    return os.path.join(os.environ["LOCALAPPDATA"], "Kasa", "kasa.kilit")


def read_key_file(path: str, password: str) -> tuple[PasswordKey, VaultState]:
    data = read_bytes(path)
    if not data.startswith(_MAGIC):
        raise ValueError("not a key file")
    key = PasswordKey.from_password(password, data[len(_MAGIC) : _SALT_END])
    try:
        content = AESGCM(key.key).decrypt(data[_SALT_END:_NONCE_END], data[_NONCE_END:], _MAGIC)
    except InvalidTag as error:
        raise WrongPasswordError from error
    return key, _convert(json.loads(content))


def _convert(old: dict[str, Any]) -> VaultState:
    return VaultState(
        keys=VaultKeys(old["restic"], old["crypt1"], old["crypt2"]),
        drive=old["drive"],
        account=old.get("hesap") or "",
        location=LOCATION,
        preferences=_convert_preferences(old.get("ayar") or {}),
        second_backup=convert_second_backup(old.get("nas")),
        sources=tuple(old.get("kaynak", ())),
        excluded=tuple(old.get("haric", ())),
        upload_limit=old.get("hiz", 1.0),
        line_speed=old.get("hat", 0.0),
        unfinished=tuple(old.get("yarim", ())),
        cleanup_pending=old.get("temiz") is False,
        upload_started=old.get("bas", 0.0),
        snapshots_before_upload=tuple(old.get("once", ())),
        verified=old.get("tamam", {}),
        damaged_files=frozenset(old.get("bozuk", ())),
        damaged_packs=tuple(old.get("bozukp", ())),
        repository_files=_convert_repository_files(old.get("kok") or {}),
        repository_hashes=old.get("kokmd5", {}),
        disk_serials=old.get("disk", {}),
        prune_old_versions=old.get("eski_ok", False),
    )


def _convert_preferences(old: dict[str, Any]) -> Preferences:
    buffer_folder = old.get("tampon") or ""
    if buffer_folder:
        buffer_folder = os.path.join(os.path.dirname(buffer_folder), BUFFER_FOLDER_NAME)
    return Preferences(
        blur_previews=old.get("bulanik", True),
        show_as_grid=old.get("izgara", True),
        buffer_folder=buffer_folder,
        buffer_gb=old.get("tampon_gb", 100),
    )


def _convert_repository_files(old: dict[str, Any]) -> dict[str, str]:
    if not old.get("config") or not old.get("keys"):
        return {}
    keys = {f"keys/{name}": content for name, content in old["keys"].items()}
    return {"config": old["config"], **keys}


def convert_second_backup(old: dict[str, str] | None) -> dict[str, str] | None:
    if not old:
        return None
    return {
        "restic": old["restic"],
        "crypt_password": old["crypt1"],
        "crypt_salt": old["crypt2"],
    }
