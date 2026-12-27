"""The password, the recovery sheet, and vaults of the first version."""

import base64
import json
import os
import secrets
from typing import Any

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from burrow import legacy
from burrow.messages import BurrowError
from burrow.recovery import read_code
from burrow.vault.key_file import PasswordKey
from burrow.vault.state import VaultState

from .lab import MB, PASSWORD, Lab, digest, write

_NEW_PASSWORD = "a new one for tests"


def test_change_the_password(lab: Lab) -> None:
    with open(lab.app.folders.key_file, "rb") as file:
        before = file.read()
    assert "error" in lab.api.change_password("wrong one here", _NEW_PASSWORD)
    assert "error" in lab.api.change_password(PASSWORD, "short")
    with open(lab.app.folders.key_file, "rb") as file:
        assert file.read() == before
    sheet = lab.api.get_recovery_sheet(PASSWORD)
    lab.call(lab.api.change_password(PASSWORD, _NEW_PASSWORD))
    lab.vault.save()
    lab.call(lab.api.lock())
    assert "error" in lab.api.unlock(PASSWORD)
    lab.call(lab.api.unlock(_NEW_PASSWORD))
    lab.wait()
    assert lab.api.get_recovery_sheet(_NEW_PASSWORD) == sheet
    assert "error" in lab.api.get_recovery_sheet(PASSWORD)


def test_open_on_a_new_computer_with_the_recovery_code(lab: Lab) -> None:
    film = write(lab.path("films", "a.mp4"), 2 * MB)
    lab.upload(lab.path("films"))
    code = lab.api.get_recovery_sheet(PASSWORD)["code"]
    _start_on_new_computer(lab)
    assert "error" in lab.api.set_up(_NEW_PASSWORD, "nonsense", "", "")
    assert "error" in lab.api.set_up(_NEW_PASSWORD, "", "", "")  # There is a vault already.
    lab.call(lab.api.set_up(_NEW_PASSWORD, f" {code[:50]}\n{code[50:]} ", "", ""))
    lab.wait()
    assert lab.files_in_vault() == {film}
    assert lab.restored_digest(film) == digest(film)


def _start_on_new_computer(lab: Lab) -> None:
    lab.app.close()
    lab.profile = lab.path("new profile")
    lab.app = lab.start_app()
    lab.api._app = lab.app


def test_damaged_code_is_refused(lab_without_vault: Lab) -> None:
    code = base64.b64encode(b'{"restic": "a"}').decode()
    with pytest.raises(BurrowError):
        read_code(code)
    assert "error" in lab_without_vault.api.set_up(_NEW_PASSWORD, code, "", "")


# ---------------------------------------------------------------- the first version


def _write_old_key_file(path: str, content: dict[str, Any]) -> None:
    salt, nonce, magic = secrets.token_bytes(16), secrets.token_bytes(12), b"KASA1"
    key = PasswordKey.from_password(PASSWORD, salt).key
    locked = AESGCM(key).encrypt(nonce, json.dumps(content).encode(), magic)
    write(path, magic + salt + nonce + locked)


def _old_content(state: VaultState, source: str) -> dict[str, Any]:
    keys = {
        name.removeprefix("keys/"): content
        for name, content in state.repository_files.items()
        if name != "config"
    }
    return {
        "drive": {},
        "hesap": "somebody@example.com",
        "nas": None,
        "hiz": 2.5,
        "hat": 7e6,
        "restic": state.keys.restic,
        "crypt1": state.keys.crypt_password,
        "crypt2": state.keys.crypt_salt,
        "kaynak": [source],
        "haric": [],
        "yarim": [],
        "tamam": state.verified,
        "bozuk": {},
        "bozukp": [],
        "temiz": True,
        "eski_ok": True,
        "kok": {"config": state.repository_files["config"], "keys": keys},
        "ayar": {"bulanik": False, "izgara": True, "tampon": r"E:\Kasa-tampon", "tampon_gb": 50},
    }


@pytest.fixture
def old_vault(lab_without_vault: Lab, monkeypatch: pytest.MonkeyPatch) -> tuple[Lab, str]:
    """A vault with the old names in the cloud, and only the old key file on this computer."""
    lab = lab_without_vault
    monkeypatch.setattr("burrow.setup.VaultState", _state_with_old_location)
    lab.set_up()
    film = write(lab.path("films", "a.mp4"), 2 * MB)
    assert lab.upload(lab.path("films")) == "done"
    content = _old_content(lab.vault.state, lab.path("films"))
    monkeypatch.undo()
    lab.legacy_key_file = lab.path("old profile", "kasa.kilit")
    _write_old_key_file(lab.legacy_key_file, content)
    _start_on_new_computer(lab)
    return lab, film


def _state_with_old_location(*arguments: Any, **options: Any) -> VaultState:
    return VaultState(*arguments, **{**options, "location": legacy.LOCATION})


def test_vault_of_the_first_version(old_vault: tuple[Lab, str]) -> None:
    lab, film = old_vault
    with open(lab.legacy_key_file, "rb") as file:
        before = file.read()
    assert lab.api.get_state()["is_set_up"]
    assert "error" in lab.api.unlock("not the password")
    assert not os.path.exists(lab.app.folders.key_file)
    lab.call(lab.api.unlock(PASSWORD))
    lab.wait()
    assert lab.is_safe(film)
    state = lab.vault.state
    assert state.location == legacy.LOCATION
    assert (state.upload_limit, state.line_speed) == (2.5, 7e6)
    assert state.preferences.buffer_folder == r"E:\Burrow-buffer"
    assert (state.preferences.buffer_gb, state.preferences.blur_previews) == (50, False)
    assert lab.check_everything() == "done"
    lab.restart()  # From now on with the new key file.
    assert os.path.exists(lab.app.folders.key_file)
    assert lab.is_safe(film)
    with open(lab.legacy_key_file, "rb") as file:
        assert file.read() == before


def test_recovery_code_of_the_first_version(old_vault: tuple[Lab, str]) -> None:
    lab, film = old_vault
    _, state = legacy.read_key_file(lab.legacy_key_file, PASSWORD)
    keys = state.keys
    old_code = {"restic": keys.restic, "crypt1": keys.crypt_password, "crypt2": keys.crypt_salt}
    code = base64.b64encode(json.dumps({**old_code, "nas": None}).encode()).decode()
    lab.legacy_key_file = ""
    _start_on_new_computer(lab)
    lab.call(lab.api.set_up(_NEW_PASSWORD, code, "", ""))
    lab.wait()
    assert lab.vault.state.location == legacy.LOCATION
    assert lab.restored_digest(film) == digest(film)
