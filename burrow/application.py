"""The program without its window: unlocking, locking, and what happens once a second."""

import os
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from . import legacy, setup
from .backup_health import BackupWatch
from .file_tree import FileTree
from .folders import Folders
from .keeping import Keeping
from .messages import BurrowError
from .open_vault import OpenVault, Overrides
from .recovery import read_code
from .settings import Settings
from .vault.key_file import PasswordKey, WrongPasswordError, read_key_file, write_key_file
from .vault.state import VaultState
from .vault.storage import GoogleDrive, Storage
from .windows import keep_awake

SHORTEST_PASSWORD = 10
_LARGEST_LOG = 10**6
_LONGEST_WAIT_FOR_JOB = 15


def open_google_drive(state: VaultState) -> Storage:
    return GoogleDrive(state.drive, state.location.folder)


class Application:
    LOCK_AFTER_SECONDS = 900

    def __init__(
        self,
        folders: Folders,
        *,
        make_storage: Callable[[VaultState], Storage] = open_google_drive,
        legacy_key_file: str = "",
        overrides: Overrides | None = None,
    ) -> None:
        self.folders = folders
        self.settings = Settings.load(folders.settings)
        self.vault: OpenVault | None = None
        self.other_backup: FileTree | None = None
        self.backup_watch = BackupWatch()
        self.keeping = Keeping(self)
        self._make_storage = make_storage
        self._legacy_key_file = legacy_key_file
        self._overrides = overrides or Overrides()
        self._last_used = time.time()
        self._film_position: object = None
        self._lock = threading.RLock()
        self._settings_lock = threading.Lock()
        self._is_closed = False
        os.makedirs(folders.profile, exist_ok=True)
        threading.Thread(target=self._keep_house, daemon=True).start()

    def note(self, text: str) -> None:
        """Why something failed, for later. Never with names of files."""
        try:
            path = self.folders.log
            if os.path.exists(path) and os.path.getsize(path) > _LARGEST_LOG:
                os.replace(path, f"{path}.old")
            with open(path, "a", encoding="utf-8") as file:
                file.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
        except OSError:
            pass

    def change_settings(self, **changes: Any) -> None:
        with self._settings_lock:
            self.settings = replace(self.settings, **changes)
            self.settings.save(self.folders.settings)

    # ---------------------------------------------------------------- unlocking and locking

    @property
    def _has_legacy_vault(self) -> bool:
        return bool(self._legacy_key_file) and os.path.exists(self._legacy_key_file)

    @property
    def is_set_up(self) -> bool:
        return os.path.exists(self.folders.key_file) or self._has_legacy_vault

    def _read_key_file(self, password: str) -> tuple[PasswordKey, VaultState]:
        try:
            if os.path.exists(self.folders.key_file):
                return read_key_file(self.folders.key_file, password)
            return legacy.read_key_file(self._legacy_key_file, password)
        except WrongPasswordError:
            time.sleep(1)
            raise BurrowError("Wrong password.") from None
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise BurrowError(
                "The key file could not be read ({detail}).", detail=type(error).__name__
            ) from error

    def unlock(self, password: str) -> None:
        with self._lock:
            if self.vault:
                return
            key, state = self._read_key_file(password)
            is_first_time = not os.path.exists(self.folders.key_file)
            self._open(key, state, save=is_first_time)

    def _open(self, key: PasswordKey, state: VaultState, *, save: bool = False) -> None:
        vault = OpenVault(
            *(self.folders, key, state, self._make_storage(state), self.note, self._overrides)
        )
        if save:
            vault.save()
        self.touch()
        self.vault = vault
        vault.start()

    def set_up(self, password: str, code: str, client_id: str, client_secret: str) -> None:
        """A new vault, or with a recovery code the existing one."""
        with self._lock:
            recovery = read_code(code) if code.strip() else None
            if self.is_set_up:
                raise BurrowError("The vault is set up already.")
            _check_new_password(password)
            drive: dict[str, str] = {}
            if self._make_storage is open_google_drive:
                drive = setup.sign_in_to_google(
                    self.folders, client_id.strip(), client_secret.strip()
                )
            try:
                if recovery:
                    state = setup.restore_vault(
                        *(self.folders, drive, recovery, self._make_test_storage)
                    )
                else:
                    state = setup.create_vault(self.folders, drive, self._make_test_storage)
                state.account = self._ask_for_account(state)
            except OSError as error:
                self.note(f"setup: {type(error).__name__} {str(error)[:80]}")
                raise BurrowError(
                    "Drive could not be reached. Check your internet connection and try again."
                ) from error
            self._open(PasswordKey.from_password(password), state, save=True)

    def _make_test_storage(self, state: VaultState) -> tuple[Storage, str]:
        return self._make_storage(state), self._overrides.local_remote

    def _ask_for_account(self, state: VaultState) -> str:
        storage = self._make_storage(state)
        try:
            return storage.account() if isinstance(storage, GoogleDrive) else ""
        finally:
            storage.close()

    def lock(self) -> None:
        with self._lock:
            vault = self.vault
            if not vault:
                return
            if not vault.worker.stop_unless_needed():
                raise BurrowError(
                    "The vault is not locked while something is running."
                    " Wait until it is done, or cancel it."
                )
            vault.worker.interrupt()
            until = time.time() + _LONGEST_WAIT_FOR_JOB
            while vault.worker.current and time.time() < until:
                time.sleep(0.05)
            self.vault = None
            self.other_backup = None
            vault.close()

    def close(self) -> None:
        """The window was closed. An upload that is running goes on at the next start."""
        self._is_closed = True
        if self.vault:
            self.vault.close()

    def change_password(self, old: str, new: str) -> None:
        vault = self.require_vault()
        self._read_key_file(old)
        _check_new_password(new)
        key = PasswordKey.from_password(new)
        trial = f"{self.folders.key_file}.trial"
        try:
            write_key_file(trial, key, vault.state)
            _, state = read_key_file(trial, new)
            is_good = state.keys == vault.state.keys
        except (OSError, ValueError, WrongPasswordError):
            is_good = False
        finally:
            if os.path.exists(trial):
                os.remove(trial)
        if not is_good:
            raise BurrowError("The new password could not be written. The old one is still valid.")
        vault.replace_key(key)

    def check_password(self, password: str) -> VaultState:
        """Asked again before the keys are shown."""
        return self._read_key_file(password)[1]

    def require_vault(self) -> OpenVault:
        if not self.vault:
            raise BurrowError("The vault is locked.")
        return self.vault

    def touch(self) -> None:
        self._last_used = time.time()

    # ---------------------------------------------------------------- once a second

    def _keep_house(self) -> None:
        is_awake = False
        while not self._is_closed:
            time.sleep(1)
            vault = self.vault
            job = vault.worker.current if vault else None
            is_needed = bool(job and vault and job.keeps_awake and not vault.worker.is_paused)
            if is_needed != is_awake:
                is_awake = is_needed
                keep_awake(is_needed)
            if not vault:
                continue
            self.backup_watch.check_if_due(self.settings.other_backup)
            if not vault.worker.is_paused:
                vault.upload_progress.sample()
            self._note_film(vault)
            try:
                self.keeping.look_at_the_clock(vault)
            except Exception as error:  # noqa: BLE001 - the vault must still be locked in time
                self.note(f"keeping: {type(error).__name__} {str(error)[:80]}")
            last_used = max(self._last_used, vault.worker.last_used)
            is_idle = time.time() - last_used > self.LOCK_AFTER_SECONDS
            is_needed = vault.worker.is_busy or self.keeping.holds_vault_open(last_used)
            if is_idle and not is_needed:
                self.lock()

    def _note_film(self, vault: OpenVault) -> None:
        """A film that is running keeps the vault open, a paused one does not."""
        film = vault.player.state
        position = (film.position, film.bytes_ready) if film and not film.problem else None
        if position and position != self._film_position:
            self._film_position = position
            self.touch()


def _check_new_password(password: str) -> None:
    if len(password) < SHORTEST_PASSWORD:
        raise BurrowError(
            "The password needs at least {count} characters.", count=SHORTEST_PASSWORD
        )
