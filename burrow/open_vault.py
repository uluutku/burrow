"""Everything that exists only while the vault is unlocked. Locking drops this object."""

import os
import threading
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from typing import Any

from .catalog import Catalog
from .changes import Changes
from .encoder import Encoder
from .engine.engine import Engine
from .file_ids import FileIds
from .file_tree import FileState
from .folders import Folders
from .jobs.leftovers import LeftoverReport
from .jobs.previews import MakePreviews
from .jobs.refresh import Refresh
from .jobs.remove import RemoveFromCloud
from .jobs.shrink import ShrinkVideos
from .jobs.upload import UndoUpload, Upload
from .messages import BurrowError, Message
from .notes import Notes
from .paths import is_disk_connected, name_of, to_vault, to_windows
from .player.player import Player, Video, WindowTexts
from .room import RoomSearch
from .shrink_plan import Fingerprint, ShrinkPlan
from .upload_progress import UploadProgress
from .vault.extras import Extras, Kind
from .vault.key_file import PasswordKey, write_key_file
from .vault.packs import PackRegistry
from .vault.part_map import PartMap
from .vault.repository import Repository
from .vault.sealing import Sealer
from .vault.state import Preferences, VaultState
from .vault.storage import Storage
from .worker import Worker

_GB = 10**9
_SMALLEST_BUFFER_GB = 5


@dataclass(frozen=True)
class Overrides:
    """What the tests replace."""

    # A folder that rclone uses instead of Google Drive.
    local_remote: str = ""
    # Options for mpv, to keep its window out of sight.
    player_options: tuple[str, ...] = ()
    # Where to look for moved files instead of on every disk.
    search_roots: tuple[str, ...] | None = None


class OpenVault:
    def __init__(
        self,
        folders: Folders,
        key: PasswordKey,
        state: VaultState,
        storage: Storage,
        note: Callable[[str], None],
        overrides: Overrides | None = None,
    ) -> None:
        overrides = overrides or Overrides()
        self.folder = folders.profile
        self.search_roots = overrides.search_roots
        self.state = state
        self.key = key
        self.note = note
        self.is_closed = False
        self._folders = folders
        self._save_lock = threading.Lock()

        packs = PackRegistry(folders.packs)
        self.repository = Repository(state, storage, folders.cache, packs)
        self.engine = Engine(
            *(state, self.repository, folders.engine),
            local_remote=overrides.local_remote,
            note=note,
        )
        sealer = Sealer(state.keys)
        self.extras = Extras(folders.extras, sealer, self.repository)
        self.file_ids = FileIds(self.extras)
        self.notes = Notes(self.extras)
        self.catalog = Catalog(state, self.repository, self.extras, sealer, self.notes)
        self.encoder = Encoder(folders.programs)
        self.player = Player(
            *(folders.programs, self.repository, self.buffer_folder),
            state.preferences.buffer_gb * _GB,
            note,
            overrides.player_options,
        )
        self.player.line.assume(state.line_speed)
        self.changes = Changes(self)
        self.worker = Worker(self, note)

        # What running jobs tell the page.
        self.upload_progress = UploadProgress(self.engine)
        self.upload_detail: Message | None = None
        self.new_records_can_be_undone = False
        self.leftovers: LeftoverReport | None = None
        # What the page showed last, so that an answer can only mean that.
        self.shrink_plan = ShrinkPlan()
        self.room: RoomSearch | None = None

    def start(self) -> None:
        """Shows what was known last time at once, then asks Drive."""
        known = threading.Thread(target=self._load_known, daemon=True)
        known.start()
        known.join(3)
        self.worker.start()
        self.worker.add(UndoUpload() if self.state.cleanup_pending else Refresh())
        self._continue_uploads(only_originals=True)
        if self.state.shrinking:  # Before the uploads, which may be waiting for the new files.
            self.worker.add(ShrinkVideos(tuple(self.state.shrinking)))
        self._continue_uploads()
        if self.state.removing:
            self.worker.add(RemoveFromCloud(self.state.removing, self.state.removing_from_list))
        threading.Thread(target=self.changes.watch_folders, daemon=True).start()

    def _load_known(self) -> None:
        try:
            self.catalog.load_known()
            self.catalog.scan_disks(lambda *_, **__: None, lambda _: None)
        except Exception as error:  # noqa: BLE001 - Drive has the true list
            self.note(f"known list: {type(error).__name__}")

    def remove_from_cloud(self, paths: tuple[str, ...], off_the_list: tuple[str, ...]) -> None:
        """Noted first: a deletion that was confirmed must not be forgotten."""
        state = self.state
        state.removing = tuple(sorted({*state.removing, *paths}))
        state.removing_from_list = tuple(sorted({*state.removing_from_list, *off_the_list}))
        self.save()
        self.worker.add(RemoveFromCloud(paths, off_the_list))

    def make_smaller(
        self,
        videos: Mapping[str, Fingerprint],
        then_upload: Collection[str] = (),
        *,
        originals_first: bool = False,
    ) -> None:
        """All of it is noted first: this can take days, and Burrow may be closed meanwhile.

        With ``originals_first``, the videos go to Drive as they are before they are replaced here.
        """
        if not videos:
            return
        state, latest = self.state, self.catalog.latest
        new = tuple(file for file in videos if to_vault(file) not in latest)
        in_drive = videos.keys() if originals_first else videos.keys() - set(new)
        originals = new if originals_first else ()
        state.shrinking = {**state.shrinking, **videos}
        state.originals_in_drive = tuple(sorted({*state.originals_in_drive, *in_drive}))
        state.unfinished = tuple(sorted({*state.unfinished, *then_upload, *originals}))
        self.save()
        if originals:
            self.worker.add(Upload(originals))
        self.worker.add(ShrinkVideos(tuple(videos)))

    def forget_shrinking(self, files: Collection[str]) -> None:
        left = {file: seen for file, seen in self.state.shrinking.items() if file not in files}
        self.state.shrinking = left
        self.state.originals_in_drive = tuple(f for f in self.state.originals_in_drive if f in left)
        self.save()

    def _continue_uploads(self, *, only_originals: bool = False) -> None:
        """Burrow or the computer was closed during an upload.

        The originals of videos that get smaller go up before that, everything else afterwards.
        """
        self.state.unfinished = unfinished = tuple(
            path
            for path in self.state.unfinished
            if os.path.exists(path) or not is_disk_connected(to_vault(path))
        )
        originals = self.state.originals_in_drive
        due = tuple(path for path in unfinished if (path in originals) == only_originals)
        if due and all(map(os.path.exists, due)):
            self.worker.add(Upload(due))

    def close(self) -> None:
        self.is_closed = True
        self.worker.stop()
        self.player.close()
        self.engine.kill()
        self.engine.close()
        self.repository.storage.close()

    def save(self) -> None:
        with self._save_lock:
            write_key_file(self._folders.key_file, self.key, self.state)

    def replace_key(self, key: PasswordKey) -> None:
        """Only the small key file is locked anew, nothing in Drive changes."""
        with self._save_lock:
            write_key_file(self._folders.key_file, key, self.state)
            self.key = key

    # ---------------------------------------------------------------- preferences

    @property
    def buffer_folder(self) -> str:
        chosen = self.state.preferences.buffer_folder
        is_there = chosen and os.path.exists(f"{os.path.splitdrive(chosen)[0]}\\")
        return chosen if is_there else self._folders.buffer

    def change_preferences(self, **changes: Any) -> None:
        if "buffer_gb" in changes:
            changes["buffer_gb"] = max(_SMALLEST_BUFFER_GB, int(changes["buffer_gb"]))
        self.state.preferences = replace(self.state.preferences, **changes)
        self.save()
        self.player.buffer.limit = self.state.preferences.buffer_gb * _GB

    def move_buffer(self, folder: str) -> None:
        if self.player.buffer.is_in_use:
            raise BurrowError("Close the video first.")
        self.player.buffer.clear()
        self.change_preferences(buffer_folder=folder)
        self.player.buffer.folder = self.buffer_folder

    @property
    def preferences(self) -> Preferences:
        return replace(self.state.preferences, buffer_folder=self.buffer_folder)

    # ---------------------------------------------------------------- videos

    def request_previews(self) -> None:
        for kind in (Kind.PREVIEWS, Kind.FRAMES):
            keys = set(self.catalog.content_keys.values())
            if any(not self.extras.has(kind, key) for key in keys):
                self.worker.add(MakePreviews(kind), unless_waiting=True)

    def part_map_of(self, path: str, look_up: bool = False) -> PartMap:
        """Where the parts of a video lie. ``look_up`` asks the catalog in Drive again."""
        key, snapshot = self.catalog.content_keys[path], self.catalog.latest[path].snapshot
        if not look_up:
            known = self.extras.read_map(key, snapshot)
            if known:
                return known
        self.repository.forget_indexes()
        self.repository.index_ids()
        node = next(iter(self.repository.files_in(snapshot, only={path})))
        part_map = self.repository.map_parts(node.part_ids)
        self.extras.write_map(key, part_map)
        return part_map

    def watch(self, path: str, texts: WindowTexts) -> None:
        state = self.catalog.tree.state(path)
        if state is None:
            raise BurrowError("This file is not in the list.")
        key, file = self.catalog.content_keys.get(path, ""), to_windows(path)
        is_here = state not in (FileState.CLOUD, FileState.UNKNOWN) and os.path.isfile(file)
        if not is_here and not key:
            raise BurrowError("This video was not found in Drive.")
        preview = self.extras.read_preview(key) if key else None
        info = preview[0] if preview else None
        video = Video(
            path,
            name_of(path),
            info.duration if info else 0,
            info.width * info.height if info else 0,
            file=file if is_here else "",
            key=key,
            find_parts=None if is_here else lambda look_up: self.part_map_of(path, look_up),
        )
        self.player.texts = texts
        self._share_the_line(not is_here)
        self.player.play(video, on_end=self._after_video)

    def _share_the_line(self, on: bool) -> None:
        self.engine.share_the_line = on
        threading.Thread(target=self.engine.apply_upload_limit, daemon=True).start()

    def _after_video(self) -> None:
        if self.is_closed or self.player.state:
            return  # Another video was opened meanwhile, or a problem is shown.
        self._share_the_line(False)
        self.state.line_speed = self.player.line.bytes_per_second or self.state.line_speed
        self.request_previews()
