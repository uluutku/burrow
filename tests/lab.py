"""A whole Burrow without its window, against a folder instead of Google Drive."""

import hashlib
import os
import re
import shutil
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from burrow.api import Api
from burrow.application import Application
from burrow.encoder import OnProgress
from burrow.file_tree import FileState
from burrow.folders import Folders
from burrow.open_vault import OpenVault, Overrides
from burrow.paths import to_vault, to_windows
from burrow.vault.state import VaultState
from burrow.vault.storage import LocalFolder, Storage
from burrow.worker import Job, Work

PASSWORD = "a password for tests"
PROGRAMS = Folders.default().programs
KB, MB = 10**3, 10**6


def write(path: str, content: int | bytes) -> str:
    """Writes these bytes, or so many random ones."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as file:
        file.write(os.urandom(content) if isinstance(content, int) else content)
    return path


def alter(path: str, position: int, content: bytes) -> None:
    """Changes a file but keeps its size and time."""
    before = os.stat(path)
    with open(path, "r+b") as file:
        file.seek(position)
        file.write(content)
    os.utime(path, (before.st_atime, before.st_mtime))


def digest(path: str) -> str:
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def eventually(condition: Callable[[], object], seconds: float = 20) -> bool:
    until = time.time() + seconds
    while time.time() < until:
        if condition():
            return True
        time.sleep(0.05)
    return bool(condition())


class Lab:
    def __init__(self, root: str, other_disk: str) -> None:
        self.root = root
        # A folder on another disk where there is one, to move files to.
        self.other_disk = other_disk
        self.cloud = os.path.join(root, "cloud")
        self.profile = os.path.join(root, "profile")
        self.notes: list[str] = []
        self.legacy_key_file = ""
        self.app = self.start_app()
        self.api = Api(self.app)

    def path(self, *parts: str) -> str:
        return os.path.join(self.root, *parts)

    def temporary_folder(self, letter: str) -> str:
        """Takes the place of a folder at the top of each disk."""
        return self.path("temporary", letter)

    # ---------------------------------------------------------------- the app

    def start_app(self) -> Application:
        application = Application(
            Folders(self.profile, PROGRAMS),
            make_storage=self._make_storage,
            legacy_key_file=self.legacy_key_file,
            overrides=Overrides(
                local_remote=self.cloud,
                player_options=("--ao=null", "--vo=null"),
                search_roots=(self.root, self.other_disk),
            ),
        )
        application.note = self.notes.append  # type: ignore[method-assign]
        return application

    def _make_storage(self, state: VaultState) -> Storage:  # noqa: ARG002
        os.makedirs(self.cloud, exist_ok=True)
        return LocalFolder(self.cloud)

    def set_up(self) -> None:
        """Makes a vault."""
        self.app.set_up(PASSWORD, "", "", "")
        assert self.wait() is None
        self.vault.state.upload_limit = 0

    def use_prepared_vault(self, prepared: str) -> None:
        """A copy of an empty vault, which takes much less time than making one."""
        shutil.copytree(prepared, self.root, dirs_exist_ok=True)
        self.app.unlock(PASSWORD)
        self.wait()
        self.vault.state.upload_limit = 0

    @property
    def vault(self) -> OpenVault:
        return self.app.require_vault()

    @property
    def storage(self) -> LocalFolder:
        storage = self.vault.repository.storage
        assert isinstance(storage, LocalFolder)
        return storage

    def restart(self) -> None:
        self.app.lock()
        self.app.unlock(PASSWORD)
        self.wait()

    def close(self) -> None:
        self.app.close()

    # ---------------------------------------------------------------- jobs

    def wait(self, seconds: float = 120) -> str | None:
        """Waits until nothing runs any more. "done", "problem", or None without a report."""
        vault = self.vault
        before = vault.worker.result
        assert eventually(
            lambda: not vault.worker.is_busy and not vault.changes.is_searching, seconds
        )
        result = vault.worker.result
        if result is before and not self._has_unread_result:
            return None
        self._has_unread_result = False
        return result["kind"] if result else None

    _has_unread_result = False

    @property
    def report(self) -> str:
        return (self.vault.worker.result or {}).get("text", "")

    def run(self, job: Job) -> str | None:
        """Runs a job and everything that follows from it, and returns how it ended."""
        self.begin(job)
        return self.wait()

    def begin(self, job: Job) -> None:
        self.vault.worker.result = None
        self._has_unread_result = True
        self.vault.worker.add(job)

    def call(self, answer: dict[str, Any]) -> dict[str, Any]:
        """For calls of the api that must succeed."""
        assert "error" not in answer, answer
        return answer

    def after(self, call: Callable[[], dict[str, Any]]) -> str | None:
        """Calls the api like the page does and waits for the job behind it."""
        self.vault.worker.result = None
        self._has_unread_result = True
        self.call(call())
        return self.wait()

    def upload(self, *paths: str) -> str | None:
        """Adds folders or files. Videos go up as they are."""

        def add() -> dict[str, Any]:
            question = self.api._check_chosen(list(paths))
            has_to_choose = question.get("moved") or question.get("changed")
            if question.get("videos") and not has_to_choose:
                return self.api.confirm_upload(False)
            return question

        return self.after(add)

    def refresh(self) -> str | None:
        return self.after(self.api.refresh)

    def check_everything(self) -> str | None:
        return self.after(lambda: self.api.check(["/"], ""))

    @contextmanager
    def at_step(
        self, beginning: str, action: Callable[[], object], number: int = 1
    ) -> Iterator[list]:
        """Does something at the moment a job announces this step."""
        original, seen = Work.step, []

        def step(work: Work, text: str, **options: Any) -> None:
            if text.startswith(beginning):
                seen.append(text)
                if len(seen) == number:
                    action()
            original(work, text, **options)

        Work.step = step  # type: ignore[method-assign]
        try:
            yield seen
        finally:
            Work.step = original  # type: ignore[method-assign]

    @contextmanager
    def while_encoding(self, action: Callable[[], object]) -> Iterator[None]:
        """Does something as soon as ffmpeg has begun to make a video smaller."""
        encoder = self.vault.encoder
        original = encoder.make_smaller

        def make_smaller(source: str, target: str, on_progress: OnProgress) -> bool:
            action()
            return original(source, target, on_progress)

        encoder.make_smaller = make_smaller  # type: ignore[method-assign]
        try:
            yield
        finally:
            encoder.make_smaller = original  # type: ignore[method-assign]

    # ---------------------------------------------------------------- what the user sees

    def state(self, file: str) -> FileState | None:
        return self.vault.catalog.tree.state(to_vault(file))

    def is_safe(self, file: str) -> bool:
        record = self.vault.catalog.tree.record(to_vault(file))
        return record is not None and record.state == FileState.BOTH and record.verified

    def files_in_vault(self) -> set[str]:
        return {to_windows(path) for path in self.vault.catalog.latest}

    def questions(self, kind: str = "") -> list[dict[str, Any]]:
        return [q for q in self.vault.changes.questions() if not kind or q["kind"] == kind]

    def accept_moves(self) -> str | None:
        self.vault.worker.result = None
        self._has_unread_result = True
        for question in self.questions("moved"):
            self.api.answer_move(question["id"], True)
        return self.wait()

    # ---------------------------------------------------------------- the cloud

    def cloud_objects(self, at_least: int = 0) -> list[str]:
        found = [
            os.path.join(folder, name) for folder, _, names in os.walk(self.cloud) for name in names
        ]
        return [path for path in found if os.path.getsize(path) >= at_least]

    def cloud_size(self) -> int:
        total = 0
        for path in self.cloud_objects():
            try:
                total += os.path.getsize(path)
            except OSError:
                continue
        return total

    def restored_digest(self, file: str) -> str:
        """Downloads a file into an empty folder and returns the hash of what arrived."""
        from burrow.jobs.restore import Restore

        target = self.path(f"restored-{re.sub(r'\D', '', str(time.time()))}")
        assert self.run(Restore((to_vault(file),), target)) == "done"
        return digest(os.path.join(target, to_vault(file)[1:].replace("/", "\\")))
