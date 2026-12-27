"""What the page can call. Every method returns JSON; a problem comes back as ``{"error": ...}``."""

import base64
import functools
import os
import re
import subprocess
from collections.abc import Callable, Collection, Sequence
from dataclasses import asdict
from typing import Any, Concatenate

import webview

from . import windows
from .application import Application
from .file_tree import IN_CLOUD, ONLY_IN_CLOUD, FileState
from .finder import BUFFER_FOLDER_NAME, Search, group_moves
from .jobs.leftovers import (
    DeleteLeftovers,
    Leftover,
    RecoverLeftovers,
    ScanLeftovers,
    folder_name_for_recovery,
)
from .jobs.moves import Moves, RecordMoves, SearchFolder
from .jobs.previews import PrepareToWatch
from .jobs.refresh import Refresh, ScanDisks
from .jobs.remove import RemoveFromCloud, RemoveHere, too_big_for_recycle_bin
from .jobs.restore import Restore
from .jobs.upload import UndoUpload, Upload
from .jobs.verify import Check
from .messages import BurrowError
from .open_vault import OpenVault
from .other_backup import read_other_backup
from .paths import files_below, is_disk_connected, is_video, to_vault, to_windows
from .player.player import WindowTexts
from .recovery import make_code

type Json = dict[str, Any]

_CONTENT_KEY = re.compile(r"[0-9a-f]{32}")
_MOST_PREVIEWS_AT_ONCE = 60
CONFIRMATION_WORD = "DELETE"


def answers[**P](
    method: Callable[Concatenate["Api", P], Any],
) -> Callable[Concatenate["Api", P], Any]:
    """Turns what went wrong into an answer for the page."""

    @functools.wraps(method)
    def call(self: "Api", *args: P.args, **kwargs: P.kwargs) -> Any:
        try:
            answer = method(self, *args, **kwargs)
            return {} if answer is None else answer
        except BurrowError as error:
            return {"error": error.message.to_json()}

    return call


class Api:
    """pywebview offers every public method to the page, so all attributes are private."""

    def __init__(self, application: Application) -> None:
        self._app = application
        self._window: webview.Window | None = None
        # Folders and files chosen in the dialog, while the page asks a question about them.
        self._chosen: tuple[list[str], Moves] = ([], ())

    @property
    def _vault(self) -> OpenVault:
        return self._app.require_vault()

    def _select(self, paths: Collection[str], state_filter: str, *states: FileState) -> list[str]:
        return self._vault.catalog.tree.select(paths, state_filter, states)

    def _ask_for_paths(self, *, folder: bool, several: bool = False) -> list[str]:
        assert self._window  # noqa: S101 - set before the page is loaded
        kind = webview.FileDialog.FOLDER if folder else webview.FileDialog.OPEN
        chosen = self._window.create_file_dialog(kind, allow_multiple=several)
        chosen = [chosen] if isinstance(chosen, str) else chosen
        return [os.path.abspath(path) for path in chosen or ()]

    # ---------------------------------------------------------------- state, asked once a second

    def get_state(self) -> Json:
        app, vault = self._app, self._app.vault
        state: Json = {
            "is_set_up": app.is_set_up,
            "is_open": vault is not None,
            "language": app.settings.language,
        }
        if not vault:
            return state
        worker, film = vault.worker, vault.player.state
        job, step = worker.current, worker.step
        other_backup = app.settings.other_backup
        return {
            **state,
            "account": vault.state.account,
            "revision": vault.catalog.revision,
            "job": job.name if job else None,
            "can_cancel": bool(job) and not isinstance(job, UndoUpload),
            "step": step.to_json() if step else None,
            "upload": vault.upload_progress.to_json(),
            "upload_detail": vault.upload_detail.to_json() if vault.upload_detail else None,
            "is_paused": worker.is_paused,
            "jobs_waiting": len(worker.waiting()),
            "result": worker.result,
            "upload_limit": vault.state.upload_limit,
            "questions": vault.changes.questions(),
            "film": film.to_json() if film else None,
            "preferences": asdict(vault.preferences),
            "other_backup": other_backup.name if other_backup else None,
            "leftovers": vault.leftovers.to_json() if vault.leftovers else None,
        }

    def touch(self) -> None:
        """The page is being used, so the vault stays open."""
        self._app.touch()

    def set_language(self, language: str) -> None:
        self._app.settings = self._app.settings.with_language(language)
        self._app.settings.save(self._app.folders.settings)

    # ---------------------------------------------------------------- unlocking and locking

    @answers
    def unlock(self, password: str) -> None:
        self._app.unlock(password)

    @answers
    def set_up(self, password: str, code: str, client_id: str, client_secret: str) -> None:
        self._app.set_up(password, code, client_id, client_secret)

    @answers
    def lock(self) -> None:
        self._app.lock()

    @answers
    def change_password(self, old: str, new: str) -> None:
        self._app.change_password(old, new)

    @answers
    def get_recovery_sheet(self, password: str) -> Json:
        state = self._app.check_password(password)
        return {
            "account": state.account,
            "keys": asdict(state.keys),
            "location": asdict(state.location),
            "second_backup": state.second_backup,
            "code": make_code(state),
        }

    @answers
    def save_recovery_sheet(self, text: str) -> Json:
        assert self._window  # noqa: S101
        chosen = self._window.create_file_dialog(
            webview.FileDialog.SAVE, save_filename="burrow-recovery.txt"
        )
        if not chosen:
            return {"saved": False}
        path = chosen if isinstance(chosen, str) else chosen[0]
        with open(path, "w", encoding="utf-8-sig") as file:
            file.write(text)
        return {"saved": True}

    # ---------------------------------------------------------------- the list

    @answers
    def list_folder(self, folder: str, state_filter: str, search: str) -> Json:
        vault = self._vault
        listed = vault.catalog.tree.list_folder(folder, state_filter, search)
        buffered = {video.key: video.size for video in vault.player.buffer.videos()}
        for file in listed["files"]:
            path = file["path"]
            key = vault.catalog.content_keys.get(path)
            file["is_video"] = is_video(path)
            file["key"] = key
            file["is_prepared"] = bool(key) and buffered.get(key, 0) >= file["size"] > 0
        return listed

    @answers
    def summarize_selection(self, paths: list[str], state_filter: str) -> Json:
        vault = self._vault
        states = vault.catalog.tree.summarize_selection(paths, state_filter)
        videos = [
            path
            for path in self._select(paths, state_filter, *ONLY_IN_CLOUD)
            if path in vault.catalog.content_keys
        ]
        return {"states": states, "videos_in_cloud": len(videos)}

    @answers
    def refresh(self) -> None:
        self._vault.worker.add(Refresh(), unless_waiting=True)

    @answers
    def load_other_backup(self) -> None:
        self._app.require_vault()
        backup = self._app.settings.other_backup
        if backup:
            self._app.other_backup = read_other_backup(backup)

    @answers
    def list_other_backup(self, folder: str, state_filter: str, search: str) -> Json:
        self._app.require_vault()
        tree = self._app.other_backup
        return tree.list_folder(folder, state_filter, search) if tree else {}

    @answers
    def get_previews(self, keys: list[str]) -> Json:
        extras = self._vault.extras
        previews = {}
        for key in filter(_CONTENT_KEY.fullmatch, keys[:_MOST_PREVIEWS_AT_ONCE]):
            preview = extras.read_preview(key)
            if preview:
                info, picture = preview
                previews[key] = {"picture": _to_data_url(picture), "duration": info.duration}
        return previews

    @answers
    def get_frames(self, key: str) -> Json:
        extras = self._vault.extras
        frames = extras.read_frames(key) if _CONTENT_KEY.fullmatch(key) else []
        return {"frames": [_to_data_url(frame) for frame in frames]}

    # ---------------------------------------------------------------- uploading

    @answers
    def choose_for_upload(self, folder: bool) -> Json:
        """Asks back when files only changed their place, or would replace an older version."""
        chosen = self._ask_for_paths(folder=folder, several=not folder)
        return self._check_chosen(chosen) if chosen else {}

    def _check_chosen(self, chosen: list[str]) -> Json:
        if any(path.startswith("\\\\") for path in chosen):
            raise BurrowError("Choose a network folder by its drive letter, for example M:.")
        moves, changed = self._compare_chosen(chosen)
        self._chosen = chosen, moves
        if not moves and not changed:
            self._add_sources()
            return {}
        old_folder = to_windows(group_moves(dict(moves))[0].old_folder) if moves else ""
        return {"changed": changed, "moved": len(moves), "old_folder": old_folder}

    def _compare_chosen(self, chosen: Sequence[str]) -> tuple[Moves, int]:
        catalog = self._vault.catalog
        lost = {
            path: (record.size, record.modified)
            for path, record in catalog.tree.files.items()
            if record.state in ONLY_IN_CLOUD
        }
        changed = 0
        for file in files_below(chosen):
            path = to_vault(file)
            try:
                if path in catalog.latest:
                    changed += not catalog.is_unchanged(path, os.stat(file))
            except OSError:
                continue
        search = Search(lost)
        search.look_through(chosen, lambda: False)
        for file in filter(os.path.isfile, chosen):
            search.look_through([os.path.dirname(file)], lambda: False)
        below = {os.path.normcase(file) for file in files_below(chosen)} if search.found else ()
        moves = tuple(
            (path, file)
            for path, file in search.found.items()
            if os.path.normcase(file) in below and to_vault(file) not in catalog.latest
        )
        return moves, changed

    @answers
    def confirm_upload(self, record_moves: bool) -> None:
        _, moves = self._chosen
        if record_moves and moves:
            self._vault.worker.add(RecordMoves(moves))
        self._add_sources()

    def _add_sources(self) -> None:
        vault = self._vault
        chosen, _ = self._chosen
        places = [to_vault(path) for path in chosen]
        below = tuple(f"{place}/" for place in places)
        vault.state.excluded = tuple(
            path
            for path in vault.state.excluded
            if path.rstrip("/") not in places and not path.startswith(below)
        )
        vault.state.sources = tuple(sorted({*vault.state.sources, *chosen}))
        vault.save()
        vault.worker.add(Upload(tuple(chosen)))

    @answers
    def upload(self, paths: list[str], state_filter: str) -> None:
        states = (FileState.LOCAL, FileState.CHANGED, FileState.BOTH)
        files = tuple(map(to_windows, self._select(paths, state_filter, *states)))
        self._vault.worker.add(Upload(files))

    @answers
    def set_upload_limit(self, megabytes_per_second: float) -> None:
        vault = self._vault
        vault.state.upload_limit = max(0.0, float(megabytes_per_second))
        vault.save()
        vault.engine.apply_upload_limit()

    @answers
    def pause(self, on: bool) -> None:
        self._vault.worker.pause(on)
        self._vault.upload_progress.forget_speed()

    @answers
    def cancel(self) -> None:
        self._vault.worker.cancel()

    # ---------------------------------------------------------------- other jobs

    @answers
    def restore(self, paths: list[str], state_filter: str, elsewhere: bool) -> None:
        states = IN_CLOUD if elsewhere else ONLY_IN_CLOUD
        chosen = tuple(self._select(paths, state_filter, *states))
        target = ""
        if elsewhere:
            folders = self._ask_for_paths(folder=True)
            if not folders:
                return
            target = folders[0]
        elif not all(
            is_disk_connected(path) for path in {path[:3]: path for path in chosen}.values()
        ):
            raise BurrowError(
                "The disk these files came from is not connected. Choose another folder."
            )
        self._vault.worker.add(Restore(chosen, target))

    @answers
    def check(self, paths: list[str], state_filter: str) -> None:
        self._vault.worker.add(Check(tuple(self._select(paths, state_filter))))

    @answers
    def prepare_to_watch(self, paths: list[str], state_filter: str) -> None:
        chosen = self._select(paths, state_filter, *ONLY_IN_CLOUD)
        self._vault.worker.add(PrepareToWatch(tuple(chosen)))

    @answers
    def count_oversized(self, paths: list[str], state_filter: str) -> Json:
        """Which of these files are too big for the recycle bin?"""
        vault = self._vault
        oversized = too_big_for_recycle_bin(
            vault, self._select(paths, state_filter, FileState.BOTH)
        )
        size = sum(vault.catalog.latest[path].size for path in oversized)
        return {"count": len(oversized), "size": size}

    @answers
    def remove_here(self, paths: list[str], state_filter: str, delete_oversized: bool) -> None:
        chosen = self._select(paths, state_filter, FileState.BOTH, FileState.CHANGED)
        self._vault.worker.add(RemoveHere(tuple(chosen), delete_oversized))

    @answers
    def remove_from_cloud(
        self, paths: list[str], state_filter: str, confirmation: str, take_off_list: bool
    ) -> None:
        _require_confirmation(confirmation)
        chosen = tuple(self._select(paths, state_filter, *IN_CLOUD))
        off_the_list = (chosen if state_filter else tuple(paths)) if take_off_list else ()
        self._vault.worker.add(RemoveFromCloud(chosen, off_the_list))

    @answers
    def take_off_list(self, paths: list[str]) -> None:
        vault = self._vault
        vault.catalog.take_off_list(paths)
        vault.save()
        vault.worker.add(ScanDisks())

    # ---------------------------------------------------------------- questions

    @answers
    def answer_move(self, question_id: str, accepted: bool) -> None:
        self._vault.changes.answer_move(question_id, accepted)

    @answers
    def answer_new_files(self, accepted: bool) -> None:
        self._vault.changes.answer_new_files(accepted)

    @answers
    def answer_old_versions(self, accepted: bool) -> None:
        self._vault.changes.answer_old_versions(accepted)

    @answers
    def show_new_place(self, paths: list[str], state_filter: str) -> None:
        folders = self._ask_for_paths(folder=True)
        if folders:
            chosen = self._select(paths, state_filter, *ONLY_IN_CLOUD)
            self._vault.worker.add(SearchFolder(tuple(chosen), folders[0]))

    @answers
    def find_here(self, paths: list[str], state_filter: str) -> Json:
        """Have some of these files been found here already, so that nobody has to download them?"""
        chosen = set(self._select(paths, state_filter, *ONLY_IN_CLOUD))
        files = self._vault.changes.moved_files_among(chosen)
        return {"count": len(files), "folder": os.path.dirname(files[0]) if files else ""}

    # ---------------------------------------------------------------- leftovers in Drive

    @answers
    def scan_leftovers(self) -> None:
        self._vault.worker.add(ScanLeftovers())

    @answers
    def dismiss_leftovers(self) -> None:
        self._vault.leftovers = None

    @answers
    def delete_leftovers(self, kinds: list[str], confirmation: str) -> None:
        _require_confirmation(confirmation)
        self._vault.worker.add(DeleteLeftovers(frozenset(map(Leftover, kinds))))

    @answers
    def recover_leftovers(self) -> None:
        folders = self._ask_for_paths(folder=True)
        if folders:
            target = os.path.join(folders[0], folder_name_for_recovery())
            self._vault.worker.add(RecoverLeftovers(target))

    # ---------------------------------------------------------------- watching

    @answers
    def watch(self, path: str, texts: dict[str, str]) -> None:
        self._app.touch()
        self._vault.watch(path, WindowTexts(**texts))

    @answers
    def play_now(self) -> None:
        self._vault.player.play_now()

    @answers
    def close_film(self) -> None:
        self._vault.player.stop()

    @answers
    def show_in_explorer(self, path: str) -> None:
        file = to_windows(path)
        if not self._vault.catalog.tree.record(path) or not os.path.isfile(file):
            raise BurrowError("This file is not on this computer. Download it first.")
        subprocess.Popen(["explorer", "/select,", file])

    # ---------------------------------------------------------------- settings

    @answers
    def set_preferences(self, changes: Json) -> Json:
        allowed = {"blur_previews", "show_as_grid", "buffer_gb"}
        self._vault.change_preferences(**{k: v for k, v in changes.items() if k in allowed})
        return asdict(self._vault.preferences)

    @answers
    def get_buffer(self) -> Json:
        buffer = self._vault.player.buffer
        return {
            "folder": buffer.folder,
            "used": buffer.bytes_used(),
            "free": buffer.bytes_free_on_disk(),
        }

    @answers
    def choose_buffer_folder(self) -> Json:
        folders = self._ask_for_paths(folder=True)
        if folders:
            folder = os.path.join(folders[0], BUFFER_FOLDER_NAME)
            if folder.startswith("\\\\") or windows.is_network_drive(folder):
                raise BurrowError("The buffer has to be on a disk of this computer.")
            self._vault.move_buffer(folder)
        return self.get_buffer()

    @answers
    def clear_buffer(self) -> Json:
        self._vault.player.buffer.clear()
        self._vault.catalog.revision += 1
        return self.get_buffer()


def _require_confirmation(typed: str) -> None:
    """The page sends the English word whatever its language is."""
    if typed != CONFIRMATION_WORD:
        raise BurrowError("Type the word to confirm.")


def _to_data_url(picture: bytes) -> str:
    return f"data:image/jpeg;base64,{base64.b64encode(picture).decode()}" if picture else ""
