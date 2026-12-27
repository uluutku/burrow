"""Both locks are exactly those of rclone and restic, so a vault can be opened by hand."""

import io
import os
import secrets
import subprocess

import pytest

from burrow.messages import DamagedError
from burrow.vault.rclone_crypt import NONCE_SIZE, RcloneCrypt, locked_size
from burrow.vault.sealing import Sealer, bundle, unbundle
from burrow.vault.state import VaultKeys

from .lab import MB, PASSWORD, PROGRAMS, Lab, digest, write

_PASSWORD, _SALT = "first secret", "second secret"


def _obscure(secret: str) -> str:
    command = [rf"{PROGRAMS}\rclone.exe", "obscure", secret]
    return subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()


def _rclone(folder: str, *arguments: str) -> None:
    environment = {
        **os.environ,
        "RCLONE_CONFIG": "/notfound",
        "RCLONE_CONFIG_LOCKED_TYPE": "crypt",
        "RCLONE_CONFIG_LOCKED_REMOTE": folder,
        "RCLONE_CONFIG_LOCKED_PASSWORD": _obscure(_PASSWORD),
        "RCLONE_CONFIG_LOCKED_PASSWORD2": _obscure(_SALT),
    }
    subprocess.run([rf"{PROGRAMS}\rclone.exe", *arguments], env=environment, check=True)


@pytest.mark.parametrize("size", [0, 1, 65_535, 65_536, 65_537, 3 * 65_536 + 7])
def test_opens_what_rclone_locked_and_the_other_way(tmp_path: object, size: int) -> None:
    plain, locked, opened = (os.path.join(str(tmp_path), n) for n in ("plain", "locked", "opened"))
    source = write(os.path.join(plain, "çığ öğle.mp4"), size)
    with open(source, "rb") as file:
        content = file.read()
    _rclone(locked, "copy", plain, "locked:a folder")
    crypt = RcloneCrypt(_PASSWORD, _SALT)
    folder, name = crypt.lock_path("a folder/çığ öğle.mp4")
    path = os.path.join(locked, folder, name)
    assert os.path.getsize(path) == locked_size(size)
    with open(path, "rb") as file:
        assert crypt.open_object(file.read()) == content

    blocks = crypt.lock_content(io.BytesIO(content), secrets.token_bytes(NONCE_SIZE))
    write(path, b"".join(blocks))
    _rclone(locked, "copy", "locked:a folder", opened)
    with open(os.path.join(opened, "çığ öğle.mp4"), "rb") as file:
        assert file.read() == content


def test_altered_object_does_not_open() -> None:
    crypt = RcloneCrypt(_PASSWORD, _SALT)
    nonce = secrets.token_bytes(NONCE_SIZE)
    locked = bytearray(b"".join(crypt.lock_content(io.BytesIO(b"x" * 100_000), nonce)))
    locked[70_000] ^= 1
    with pytest.raises(DamagedError):
        crypt.open_object(bytes(locked))


def test_foreign_name_is_recognized() -> None:
    assert RcloneCrypt(_PASSWORD, _SALT).open_name("my notes.txt") is None
    locked = RcloneCrypt("another", "key").lock_name("a.txt")
    assert RcloneCrypt(_PASSWORD, _SALT).open_name(locked) != "a.txt"


def test_vault_opens_with_plain_restic_and_rclone(lab: Lab) -> None:
    """The steps on the recovery sheet, without Burrow."""
    film = write(lab.path("films", "a.mp4"), 3 * MB)
    assert lab.upload(lab.path("films")) == "done"
    sheet = lab.call(lab.api.get_recovery_sheet(PASSWORD))
    environment = {
        **os.environ,
        "PATH": f"{PROGRAMS}{os.pathsep}{os.environ['PATH']}",
        "RCLONE_CONFIG": "/notfound",
        "RCLONE_CONFIG_VAULT_TYPE": "crypt",
        "RCLONE_CONFIG_VAULT_REMOTE": lab.cloud,
        "RCLONE_CONFIG_VAULT_PASSWORD": _obscure(sheet["keys"]["crypt_password"]),
        "RCLONE_CONFIG_VAULT_PASSWORD2": _obscure(sheet["keys"]["crypt_salt"]),
        "RESTIC_PASSWORD": sheet["keys"]["restic"],
        "RESTIC_CACHE_DIR": lab.path("other cache"),
    }
    target = lab.path("by hand")
    repository = f"rclone:vault:{sheet['location']['repository']}"
    command = ["-r", repository, "restore", "latest", "--target", target]
    # restic may not set the time of a system folder such as C:/Users, which is only a warning here.
    subprocess.run([rf"{PROGRAMS}\restic.exe", *command], env=environment, check=False)
    (restored,) = [os.path.join(f, n) for f, _, names in os.walk(target) for n in names]
    assert digest(restored) == digest(film)


def test_sealed_files() -> None:
    sealer = Sealer(VaultKeys("a", "b", "c"))
    items = {"one": b"1" * 1000, "two": b""}
    sealed = sealer.seal(bundle(items))
    assert b"one" not in sealed
    assert unbundle(sealer.unseal(sealed)) == items
    with pytest.raises(DamagedError):
        sealer.unseal(sealed[:-1] + bytes([sealed[-1] ^ 1]))
    with pytest.raises(DamagedError):
        Sealer(VaultKeys("a", "b", "d")).unseal(sealed)
