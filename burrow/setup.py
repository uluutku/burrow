"""Makes a new vault, or opens an existing one with its recovery code on a new computer."""

import re
import secrets
import subprocess
import tempfile
from collections.abc import Callable

from .engine.engine import Engine
from .folders import Folders
from .messages import BurrowError
from .recovery import RecoveryCode
from .vault.packs import PackRegistry
from .vault.repository import Repository
from .vault.state import VaultKeys, VaultState
from .vault.storage import Storage
from .windows import start_process

type MakeStorage = Callable[[VaultState], tuple[Storage, str]]
"""The storage of a vault, and the folder that rclone uses instead of Drive in the tests."""

_SIGN_IN_TIMEOUT = 300


def sign_in_to_google(folders: Folders, client_id: str, client_secret: str) -> dict[str, str]:
    """Opens the browser and waits until the user has agreed there."""
    if not client_id or not client_secret:
        raise BurrowError("Enter the client ID and the client secret of your Google app first.")
    process = start_process(
        [f"{folders.programs}\\rclone.exe", "authorize", "drive", client_id, client_secret]
    )
    try:
        output, _ = process.communicate(timeout=_SIGN_IN_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        output, _ = process.communicate()
    token = re.search(rb'\{"access_token".*\}', output)
    if not token:
        raise BurrowError("The sign-in to Google was not completed.")
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "scope": "drive",
        "token": token[0].decode(),
    }


def create_vault(folders: Folders, drive: dict[str, str], make_storage: MakeStorage) -> VaultState:
    keys = VaultKeys(*(secrets.token_hex(32) for _ in range(3)))
    state = VaultState(keys, drive)
    storage, local_remote = make_storage(state)
    try:
        if storage.walk([]):
            raise BurrowError(
                "There is a Burrow vault in this Drive already."
                " To open it, use the code on its recovery sheet."
            )
        with tempfile.TemporaryDirectory() as cache:
            repository = Repository(state, storage, cache, PackRegistry(folders.packs))
            engine = Engine(state, repository, folders.engine, local_remote=local_remote)
            engine.open()
            try:
                result = engine.run("init", timeout=120)
            finally:
                engine.close()
            if not result.ok:
                raise BurrowError("The vault could not be made: {detail}", detail=result.summary)
            _ = repository.master_key  # Proves that it opens, and keeps copies of its key files.
    finally:
        storage.close()
    return state


def restore_vault(
    folders: Folders, drive: dict[str, str], code: RecoveryCode, make_storage: MakeStorage
) -> VaultState:
    for location in code.possible_locations:
        state = VaultState(code.keys, drive, location=location, second_backup=code.second_backup)
        storage, _ = make_storage(state)
        try:
            with tempfile.TemporaryDirectory() as cache:
                repository = Repository(state, storage, cache, PackRegistry(folders.packs))
                if repository.list_folder(repository.path_of("keys")):
                    _ = repository.master_key
                    return state
        finally:
            storage.close()
    raise BurrowError("This Drive has no vault that opens with this code.")
