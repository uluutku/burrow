"""What the page can call. Every method returns JSON; a problem comes back as ``{"error": ...}``."""

import base64
import contextlib
import functools
import os
import re
import subprocess
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict
from typing import Any, Concatenate

import webview

from . import windows
from .application import Application
from .file_tree import HERE_AND_IN_CLOUD, IN_CLOUD, ONLY_IN_CLOUD, SAVED_HERE, FileState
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
from .jobs.remove import RemoveHere, too_big_for_recycle_bin
from .jobs.restore import Restore, RestoreVersion
from .jobs.upload import UndoUpload, Upload
from .jobs.verify import Check
from .messages import BurrowError
from .open_vault import OpenVault
from .other_backup import read_other_backup
from .paths import as_folder, files_below, is_disk_connected, is_video, to_vault, to_windows
from .player.player import WindowTexts
from .recovery import make_code
from .room import RoomSearch, make_room
from .shrink_plan import plan_shrinking
from .video_rules import may_be_convertible

type Json = dict[str, Any]

_CONTENT_KEY = re.compile(r"[0-9a-f]{32}")
_MOST_PREVIEWS_AT_ONCE = 60
CONFIRMATION_WORD = "DELETE"
# A file that changed after its upload is not among them: the user has to look at it first.
_MAY_GET_SMALLER = (FileState.LOCAL, FileState.BOTH)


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


def _refuse_network_names(paths: Iterable[str]) -> None:
    if any(path.startswith("\\\\") for path in paths):
        raise BurrowError("Choose a network folder by its drive letter, for example M:.")


def _sum_up_oversized(sizes: Mapping[str, int]) -> Json:
    oversized = too_big_for_recycle_bin(sizes)
    return {"count": len(oversized), "size": sum(sizes[path] for path in oversized)}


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
            return {**state, "kept_folders_wait": app.keeping.waits_for_password}
        worker, film = vault.worker, vault.player.state
        job, step = worker.current, worker.step
        other_backup, health = app.settings.other_backup, app.backup_watch.health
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
            "keeping": app.keeping.to_json(vault),
            "backup_health": health.to_json() if health else None,
            "leftovers": vault.leftovers.to_json() if vault.leftovers else None,
        }

    def touch(self) -> None:
        """The page is being used, so the vault stays open."""
        self._app.touch()

    def set_language(self, language: str) -> None:
        self._app.change_settings(language=language)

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
        kept = {as_folder(entry["folder"]): entry for entry in self._app.keeping.folders(vault)}
        for subfolder in listed["folders"]:
            subfolder["kept"] = kept.get(subfolder["path"])
        buffered = {video.key: video.size for video in vault.player.buffer.videos()}
        listed["earlier_bytes"] = vault.catalog.versions.bytes
        for file in listed["files"]:
            path = file["path"]
            file["earlier"] = len(vault.catalog.versions.of(path))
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
        new_videos, saved_videos = (
            sum(map(may_be_convertible, self._select(paths, state_filter, state)))
            for state in _MAY_GET_SMALLER
        )
        versions = vault.catalog.versions
        everything = self._select(paths, state_filter) if versions.paths else ()
        with_versions = versions.paths & set(everything)
        smaller = vault.state.smaller
        changed = self._select(paths, state_filter, FileState.CHANGED) if smaller else ()
        return {
            "states": states,
            "videos_in_cloud": len(videos),
            "videos_here": new_videos + saved_videos,
            "new_videos": new_videos,
            "earlier_versions": sum(len(versions.of(path)) for path in with_versions),
            "originals_kept": sum(path in smaller for path in changed),
        }

    @answers
    def refresh(self) -> None:
        self._vault.worker.add(Refresh(), unless_waiting=True)

    @answers
    def load_other_backup(self) -> None:
        self._app.require_vault()
        backup = self._app.settings.other_backup
        if backup:
            self._app.backup_watch.check_soon()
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
        _refuse_network_names(chosen)
        moves, changed = self._compare_chosen(chosen)
        self._chosen = chosen, moves
        smaller = self._vault.state.smaller
        videos = len(self._new_videos())
        if not moves and not changed and not videos:
            self._add_sources()
            return {}
        old_folder = to_windows(group_moves(dict(moves))[0].old_folder) if moves else ""
        return {
            "changed": len(changed),
            "originals_kept": sum(path in smaller for path in changed),
            "moved": len(moves),
            "old_folder": old_folder,
            "videos": videos,
        }

    def _new_videos(self) -> list[str]:
        """Videos among the chosen files that are not in Drive, neither here nor from elsewhere."""
        chosen, moves = self._chosen
        moved, latest = {file for _, file in moves}, self._vault.catalog.latest
        return [
            file
            for file in files_below(chosen)
            if may_be_convertible(file) and file not in moved and to_vault(file) not in latest
        ]

    def _compare_chosen(self, chosen: Sequence[str]) -> tuple[Moves, list[str]]:
        catalog = self._vault.catalog
        lost = {
            path: (record.size, record.modified)
            for path, record in catalog.tree.files.items()
            if record.state in ONLY_IN_CLOUD
        }
        changed = []
        for file in files_below(chosen):
            path = to_vault(file)
            try:
                is_known = path in catalog.latest
                if is_known and catalog.compare(path, os.stat(file)) == FileState.CHANGED:
                    changed.append(path)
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
    def confirm_upload(self, record_moves: bool, make_smaller: bool = False) -> None:
        _, moves = self._chosen
        if record_moves and moves:
            self._vault.worker.add(RecordMoves(moves))
        if make_smaller:
            self._shrink_as_planned(then_upload=self._chosen[0])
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
    def upload(self, paths: list[str], state_filter: str, make_smaller: bool = False) -> None:
        states = (FileState.LOCAL, *HERE_AND_IN_CLOUD)
        files = tuple(map(to_windows, self._select(paths, state_filter, *states)))
        if make_smaller:
            self._shrink_as_planned(then_upload=files)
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

    # ---------------------------------------------------------------- making videos smaller

    @answers
    def plan_shrinking(self, paths: list[str], state_filter: str, only_new: bool) -> Json:
        """What would get smaller among the selected videos. Nothing is changed yet."""
        states = (FileState.LOCAL,) if only_new else _MAY_GET_SMALLER
        return self._plan(map(to_windows, self._select(paths, state_filter, *states)))

    @answers
    def plan_shrinking_of_chosen(self) -> Json:
        """The same for files that were chosen for an upload."""
        return self._plan(self._new_videos())

    def _plan(self, files: Iterable[str]) -> Json:
        vault = self._vault
        plan = plan_shrinking(files, vault.encoder, vault.notes.incompressible)
        vault.shrink_plan = plan
        in_drive = sum(to_vault(file) in vault.catalog.latest for file in plan.videos)
        return {**plan.to_json(), "in_drive": in_drive}

    def _shrink_as_planned(self, then_upload: Collection[str]) -> None:
        self._vault.make_smaller(self._vault.shrink_plan.videos, then_upload)

    @answers
    def shrink(self, originals_first: bool = False) -> None:
        """With ``originals_first``, Drive gets the originals of new videos before."""
        vault = self._vault
        vault.make_smaller(vault.shrink_plan.videos, originals_first=originals_first)

    # ---------------------------------------------------------------- folders that are kept

    @answers
    def get_keeping(self) -> Json:
        return self._app.keeping.describe(self._vault)

    @answers
    def choose_kept_folder(self) -> None:
        self._keep(self._ask_for_paths(folder=True, several=False))

    @answers
    def keep_folders(self, paths: list[str]) -> None:
        self._keep([to_windows(path.rstrip("/")) for path in paths if path.endswith("/")])

    def _keep(self, folders: list[str]) -> None:
        _refuse_network_names(folders)
        if folders:
            self._app.keeping.keep(self._vault, folders)
            self._vault.worker.add(ScanDisks())

    @answers
    def stop_keeping(self, folder: str) -> None:
        self._app.keeping.stop_keeping(self._vault, folder)

    @answers
    def change_keeping(self, changes: Json) -> None:
        self._app.require_vault()
        self._app.keeping.change_by_user(changes)

    @answers
    def check_kept_folders(self) -> None:
        self._app.require_vault()
        self._app.keeping.check_now()

    # ---------------------------------------------------------------- room on the disks

    @answers
    def get_disks(self) -> Json:
        self._app.require_vault()
        return {"disks": [disk._asdict() for disk in windows.fixed_disks()]}

    @answers
    def look_for_room(self, letter: str) -> None:
        vault = self._vault
        if not vault.catalog.is_loaded:
            raise BurrowError("The list is still being read. Try again in a moment.")
        self.stop_looking_for_room()
        vault.room = RoomSearch(vault, letter)

    @answers
    def get_room(self) -> Json:
        room = self._vault.room
        return room.to_json() if room else {}

    @answers
    def stop_looking_for_room(self) -> None:
        room = self._vault.room
        if room:
            room.stop()

    @answers
    def count_oversized_in_room(self, ids: list[str]) -> Json:
        room = self._vault.room
        sizes = {}
        for item in room.chosen(ids) if room else ():
            for file in item.files:
                with contextlib.suppress(OSError):  # Deleted since the search.
                    sizes[to_vault(file)] = os.path.getsize(file)
        return _sum_up_oversized(sizes)

    @answers
    def make_room(self, ids: list[str], delete_oversized: bool) -> None:
        vault = self._vault
        if vault.room:
            make_room(vault, vault.room.chosen(ids), delete_oversized=delete_oversized)

    @answers
    def open_room_folder(self, item_id: str) -> None:
        room = self._vault.room
        for item in room.chosen([item_id]) if room else ():
            subprocess.Popen(["explorer", item.folder])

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
            raise _disk_is_gone()
        self._vault.worker.add(Restore(chosen, target))

    @answers
    def get_versions(self, path: str) -> Json:
        return {"versions": self._vault.catalog.versions.describe(path)}

    @answers
    def restore_version(self, path: str, snapshot: str, elsewhere: bool) -> None:
        folder = ""
        if elsewhere:
            folders = self._ask_for_paths(folder=True)
            if not folders:
                return
            folder = folders[0]
        elif not is_disk_connected(path):
            raise _disk_is_gone()
        self._vault.worker.add(RestoreVersion(path, snapshot, folder))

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
        chosen = self._select(paths, state_filter, *SAVED_HERE)
        return _sum_up_oversized({path: self._vault.catalog.size_here(path) for path in chosen})

    @answers
    def remove_here(self, paths: list[str], state_filter: str, delete_oversized: bool) -> None:
        chosen = self._select(paths, state_filter, *HERE_AND_IN_CLOUD)
        self._vault.worker.add(RemoveHere(tuple(chosen), delete_oversized))

    @answers
    def remove_from_cloud(
        self, paths: list[str], state_filter: str, confirmation: str, take_off_list: bool
    ) -> None:
        _require_confirmation(confirmation)
        chosen = tuple(self._select(paths, state_filter, *IN_CLOUD))
        off_the_list = (chosen if state_filter else tuple(paths)) if take_off_list else ()
        self._vault.remove_from_cloud(chosen, off_the_list)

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
    def answer_many_changes(self, folder: str, accepted: bool) -> None:
        self._vault.changes.answer_many_changes(folder, accepted)
        if accepted:
            self._app.keeping.check_now()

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


def _disk_is_gone() -> BurrowError:
    return BurrowError("The disk these files came from is not connected. Choose another folder.")


def _require_confirmation(typed: str) -> None:
    """The page sends the English word whatever its language is."""
    if typed != CONFIRMATION_WORD:
        raise BurrowError("Type the word to confirm.")


def _to_data_url(picture: bytes) -> str:
    return f"data:image/jpeg;base64,{base64.b64encode(picture).decode()}" if picture else ""
