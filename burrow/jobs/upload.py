"""Uploading. A file counts as stored only when the hashes of its whole group are confirmed."""

import json
import os
import socket
import time
from collections.abc import Collection, Iterable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar

from ..catalog import KEEPS_REPLACED_TAG
from ..file_tree import FileState
from ..finder import to_timestamp
from ..messages import BurrowError, DamagedError, Message, MissingError, message
from ..paths import disk_root, files_below, is_video, name_of, to_vault
from ..worker import Job, Work
from .previews import Pictures, keep_head_start, make_pictures
from .refresh import refresh, scan_disks, synchronize_extras
from .verify import (
    compare_packs,
    forget_deleted_packs,
    note_affected_files,
    open_random_part,
    repair_index,
)

if TYPE_CHECKING:
    from ..open_vault import OpenVault

SNAPSHOT_TAG = "burrow"
# Videos lie one after the other in big pieces and as they are, so that they can be played from
# Drive. Everything else is packed tighter.
_VIDEO_OPTIONS = ("--pack-size", "64", "--read-concurrency", "1", "--compression", "off")
_OTHER_OPTIONS = ("--pack-size", "32")
_SOME_FILES_UNREADABLE = 3


@dataclass(frozen=True)
class Upload(Job):
    name: ClassVar[str] = "upload"
    # Windows paths of files and folders.
    paths: tuple[str, ...] = ()

    def prepare(self, vault: "OpenVault") -> None:
        note_start_of_upload(vault)

    def on_cancel(self, vault: "OpenVault") -> None:
        cancel_upload(vault, self.paths)

    def run(self, work: Work) -> Message:
        missing = [path for path in self.paths if not os.path.exists(path)]
        if missing:
            raise BurrowError("Not found: {name}", name=os.path.basename(missing[0]))
        result = Uploader(work, self.paths).run()
        if result.unreadable:
            raise BurrowError(
                "{count:file was|files were} uploaded and verified."
                " {unreadable:file|files} could not be read: {name}",
                count=result.verified,
                unreadable=len(result.unreadable),
                name=os.path.basename(result.unreadable[0]),
            )
        if not result.verified:
            return message("These files are uploaded and verified already.")
        return message(
            "{count:file|files} uploaded. All pieces in Drive have the right hash.",
            count=result.verified,
        )


@dataclass(frozen=True)
class UndoUpload(Job):
    """After a cancelled upload: takes back what already went to Drive."""

    name: ClassVar[str] = "undo-upload"

    def run(self, work: Work) -> Message:
        undo_upload(work)
        return message("The upload was cancelled, and what had gone to Drive was deleted.")


def note_start_of_upload(vault: "OpenVault") -> None:
    """Only what comes from now on may be taken back after a cancel."""
    if not vault.state.cleanup_pending:
        vault.state.upload_started = time.time()
        vault.state.snapshots_before_upload = tuple(vault.catalog.snapshots)


def cancel_upload(vault: "OpenVault", paths: Collection[str]) -> None:
    state = vault.state
    state.unfinished = tuple(path for path in state.unfinished if path not in paths)
    state.sources = tuple(path for path in state.sources if path not in paths)
    state.cleanup_pending = True
    vault.save()


def undo_upload(work: Work) -> None:
    work.step("Cancelled. Deleting what had gone to Drive")
    vault, state = work.vault, work.vault.state
    state.cleanup_pending = True
    vault.save()
    work.engine.remove_stale_locks()
    new_snapshots = []
    for snapshot_id in vault.repository.snapshot_ids():
        if snapshot_id not in state.snapshots_before_upload:
            about = vault.repository.read_file("snapshots", snapshot_id)
            is_ours = about.get("hostname", "").lower() == socket.gethostname().lower()
            if is_ours and to_timestamp(about["time"]) >= state.upload_started - 1:
                new_snapshots.append(snapshot_id)
    if new_snapshots:
        _require_undone(work.engine.run("forget", *new_snapshots))
    work.step("Deleting pieces in Drive", unit="pieces")
    # Drops only pieces that nobody needs and moves nothing.
    options = ("--retry-lock", "20s", "--max-unused", "unlimited")
    result = work.engine.follow("prune", *options, on_progress=work.progress)
    work.check_cancelled()
    _require_undone(result)
    state.cleanup_pending = False
    vault.save()
    forget_deleted_packs(work)
    refresh(work)
    synchronize_extras(work)


def _require_undone(result) -> None:
    if not result.ok:
        raise BurrowError(
            "What had gone to Drive could not be deleted. Burrow tries again at the next start:"
            " {detail}",
            detail=result.summary,
        )


@dataclass
class UploadResult:
    verified: int = 0
    unreadable: list[str] = field(default_factory=list)


class Uploader:
    """Uploads files in groups. Each group is one snapshot and is verified before the next one."""

    GROUP_BYTES = 8 * 10**9
    GROUP_FILES = 100_000

    def __init__(
        self,
        work: Work,
        paths: Iterable[str],
        *,
        is_move: bool = False,
        with_pictures: Collection[str] = (),
        goes_on_at_start: bool = True,
        keeps_replaced: bool = False,
    ) -> None:
        """A move uploads files whose content should be in the vault already.

        Without ``goes_on_at_start``, somebody else remembers what is left after a crash. With
        ``keeps_replaced``, older versions of these files stay in Drive for a while.
        """
        self._work = work
        self._vault = work.vault
        self._paths = tuple(paths)
        self._is_move = is_move
        self._with_pictures = with_pictures
        self._goes_on_at_start = goes_on_at_start
        self._tags = (SNAPSHOT_TAG, *((KEEPS_REPLACED_TAG,) if keeps_replaced else ()))
        self._file_ids: dict[str, int] = {}
        self._result = UploadResult()
        self._most_bytes_for_move = 0
        self._has_new_content = False

    def run(self) -> UploadResult:
        work, vault, state = self._work, self._vault, self._vault.state
        if self._goes_on_at_start:
            state.unfinished = tuple(sorted({*state.unfinished, *self._paths}))
            vault.save()
        work.engine.remove_stale_locks()
        refresh(work)
        files = self._list_files()
        if state.damaged_packs and any(to_vault(f) in state.damaged_files for f, _ in files):
            repair_index(work)
        if files and not self._is_move:
            self._require_room(files)
        total = sum(size for _, size in files)
        vault.upload_progress.total, vault.upload_progress.files = total, len(files)
        self._most_bytes_for_move = 64 * 10**6 + 2000 * len(files)
        if self._is_move:
            work.step(
                "Comparing the files in the new place with the vault", total=total, unit="bytes"
            )
        comparing = work.current_step
        done = 0
        for group in self._group(files):
            work.show_step(comparing if self._is_move else None)
            self._upload_group(group, done)
            done += sum(size for _, size in group)
        damaged: list[str] = []
        if files:
            damaged = compare_packs(work)
            synchronize_extras(work)
        if damaged:
            note_affected_files(work, damaged)
            scan_disks(work)
        state.unfinished = tuple(path for path in state.unfinished if path not in self._paths)
        vault.save()
        if damaged:
            raise BurrowError(
                "{count:piece|pieces} in Drive went bad. The files they belong to are marked"
                " as not verified. Do not delete the ones here; select them and upload again.",
                count=len(damaged),
            )
        return self._result

    def _list_files(self) -> list[tuple[str, int]]:
        """Files that are not in the vault yet, videos first."""
        self._work.step("Counting the files to upload")
        tree, latest = self._vault.catalog.tree, self._vault.catalog.latest
        damaged = self._vault.state.damaged_files
        files = []
        for file in dict.fromkeys(files_below(self._paths)):
            path = to_vault(file)
            record = tree.record(path)
            if path in latest and record and record.state == FileState.BOTH and record.verified:
                continue
            if record and record.state == FileState.SMALLER and path not in damaged:
                continue  # Drive has the original, which is better.
            try:
                stat = os.stat(file)
            except OSError:
                self._result.unreadable.append(file)
                continue
            files.append((file, stat.st_size))
            self._file_ids[path] = stat.st_ino
            if len(files) % 500 == 0:
                self._work.check_cancelled()
                self._work.progress(len(files))
        files.sort(key=lambda item: (not is_video(item[0]), item[0].lower()))
        return files

    def _require_room(self, files: Sequence[tuple[str, int]]) -> None:
        # What seems to be there already is not sent again.
        known = {(name_of(path).lower(), e.size) for path, e in self._vault.catalog.latest.items()}
        needed = sum(s for f, s in files if (os.path.basename(f).lower(), s) not in known)
        free = self._vault.repository.storage.free_bytes()
        if free is None or needed <= free:
            return
        state = self._vault.state
        state.unfinished = tuple(path for path in state.unfinished if path not in self._paths)
        self._vault.save()
        raise BurrowError(
            "Drive has too little room: {needed:size} needed, {free:size} free."
            " Nothing was uploaded.",
            needed=needed,
            free=free,
        )

    def _group(self, files: Sequence[tuple[str, int]]) -> Iterator[list[tuple[str, int]]]:
        """Videos and other files never share a group, because they are stored differently."""
        group: list[tuple[str, int]] = []
        group_bytes = 0
        for file, size in files:
            is_full = group_bytes + size > self.GROUP_BYTES or len(group) >= self.GROUP_FILES
            if group and (is_full or is_video(file) != is_video(group[-1][0])):
                yield group
                group, group_bytes = [], 0
            group.append((file, size))
            group_bytes += size
        if group:
            yield group

    # ---------------------------------------------------------------- one group

    def _upload_group(self, group: list[tuple[str, int]], done: int) -> None:
        work, vault = self._work, self._vault
        files = [file for file, _ in group]
        size = sum(size for _, size in group)
        are_videos = is_video(files[0])
        vault.upload_progress.begin_group(done, size)
        vault.upload_detail = message("Reading and locking the files")
        # Pictures are made while the files are uploaded; the disk has to read them anyway.
        with ThreadPoolExecutor(2) as pool:
            pictures: dict[str, Future[Pictures]] = {}
            if are_videos:
                probe = vault.player.probe
                pictures = {
                    file: pool.submit(make_pictures, probe, file, lambda: work.is_cancelled)
                    for file in files
                    if file not in self._with_pictures
                }
            snapshot_id, code, detail = self._run_backup(files, size, done, are_videos)
            was_successful = code in (0, _SOME_FILES_UNREADABLE) and not work.is_cancelled
            pool.shutdown(wait=was_successful, cancel_futures=not was_successful)
        work.check_cancelled()
        if self._is_move and work.engine.transferred()[0] > self._most_bytes_for_move:
            self._has_new_content = True  # It may be done before the first status line.
        if self._has_new_content:
            raise BurrowError(
                "The files that were found have other content than the ones in the vault."
                ' No record was changed. To upload them as new files, use "Upload folder".'
            )
        if snapshot_id is None or code not in (0, _SOME_FILES_UNREADABLE):
            is_gone = os.path.exists(disk_root(to_vault(files[0]))) and not any(
                map(os.path.exists, files)
            )
            if is_gone:  # Moved away or deleted meanwhile.
                self._result.unreadable += files
                vault.upload_progress.end_group(done + size)
                return
            vault.note(f"backup: {code}")
            raise BurrowError(
                "The upload stopped: {detail} No unverified file counts as uploaded."
                " It goes on from here when you start it again.",
                detail=detail,
            )
        vault.upload_progress.end_group(done + size)
        self._confirm_group(files, snapshot_id, pictures)

    def _run_backup(
        self, files: list[str], size: int, done: int, are_videos: bool
    ) -> tuple[str | None, int, str]:
        snapshot_id = None

        def read_line(line: bytes) -> None:
            nonlocal snapshot_id
            try:
                said = json.loads(line)
            except ValueError:
                return
            if said.get("message_type") == "summary":
                snapshot_id = said.get("snapshot_id")
            elif said.get("message_type") == "status":
                self._show_status(said, size, done)

        result = self._work.engine.follow(
            *("backup", "--json", "--tag", ",".join(self._tags), *self._time_arguments()),
            *(_VIDEO_OPTIONS if are_videos else _OTHER_OPTIONS),
            *("--files-from-verbatim", "-"),
            stdin="".join(f"{file}\n" for file in files).encode(),
            on_line=read_line,
        )
        return snapshot_id, result.code, result.summary

    def _time_arguments(self) -> Sequence[str]:
        """If the clock was ahead during an earlier upload, this one still has to count as newer."""
        latest = max(
            (to_timestamp(item.time) for item in self._vault.catalog.snapshots.values()), default=0
        )
        if latest < time.time() - 1:
            return ()
        return "--time", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(latest + 1))

    def _show_status(self, said: dict, size: int, done: int) -> None:
        vault = self._vault
        read = min(size, said.get("bytes_done", 0))
        vault.upload_progress.read = done + read
        if self._is_move:
            self._work.progress(done + read)
            sent, _ = self._work.engine.transferred()
            if not self._has_new_content and sent > self._most_bytes_for_move:
                # Not the same content after all, and nothing is uploaded without being asked.
                self._has_new_content = True
                self._work.engine.kill()
        current = said.get("current_files")
        if read >= size:
            vault.upload_detail = message("Sending the rest to Drive")
        elif current:
            vault.upload_detail = message("Uploading: {name}", name=os.path.basename(current[0]))

    def _confirm_group(
        self, files: list[str], snapshot_id: str, pictures: dict[str, Future[Pictures]]
    ) -> None:
        work, vault, state = self._work, self._vault, self._vault.state
        refresh(work)
        latest = vault.catalog.latest
        paths = {file: to_vault(file) for file in files}
        self._result.unreadable += [file for file, path in paths.items() if path not in latest]
        open_random_part(work, of_latest_upload=True)
        self._keep_pictures(pictures)
        work.check_cancelled()
        original = vault.catalog.snapshots[snapshot_id].original
        state.verified = state.verified | {original: time.strftime("%Y-%m-%d")}
        state.damaged_files -= set(paths.values())
        ids = {path: self._file_ids[path] for path in paths.values() if path in self._file_ids}
        vault.file_ids.note(original, ids)
        self._result.verified += sum(path in latest for path in paths.values())
        vault.save()
        scan_disks(work)

    def _keep_pictures(self, pictures: dict[str, Future[Pictures]]) -> None:
        """A video for which this fails is still stored safely."""
        work, vault = self._work, self._vault
        work.step("Making pictures and a quick start", total=len(pictures), unit="videos")
        for count, (file, made) in enumerate(pictures.items(), 1):
            work.check_cancelled()
            key = vault.catalog.content_keys.get(to_vault(file))
            if not key:
                continue
            try:
                info, preview, frames = made.result()
                vault.extras.write_preview(key, info, preview)
                vault.extras.write_frames(key, frames)
                keep_head_start(work, file, key)
            except (OSError, ValueError, MissingError, DamagedError) as error:
                vault.note(f"pictures: {type(error).__name__} {str(error)[:60]}")
            work.progress(count)
