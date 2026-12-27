"""Everything in the vault's folder in Drive that no file in the list needs."""

import contextlib
import hashlib
import os
import re
import shutil
import threading
import time
from collections.abc import Collection, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, ClassVar

from .. import legacy
from ..files import read_bytes, remove_if_there, write_whole
from ..finder import to_timestamp
from ..messages import BurrowError, DamagedError, Message, MissingError, message
from ..vault.extras import FOLDER as EXTRAS_FOLDER
from ..vault.extras import IN_CLOUD
from ..vault.lost_files import LostFileSearch
from ..vault.part_map import Place
from ..vault.rclone_crypt import MAGIC
from ..vault.repository import FileNode, Repository
from ..vault.state import VaultState
from ..vault.storage import StoredObject
from ..worker import CancelledError, Job, Work
from .refresh import refresh, synchronize_extras
from .remove import delete_unused_pieces
from .restore import KEPT_FREE
from .verify import forget_deleted_packs

_LARGEST_LOCKED_FILE = 64 * 10**6
_UNITS = ("B", "KiB", "MiB", "GiB", "TiB")
_WINDOWS_FORBIDS = re.compile(r'[<>:"|?*\\\x00-\x1f]|[. ]+$')
# Small files of an earlier version, and what a test of the connection may leave behind.
_FORMER = re.compile(rf"{legacy.EXTRAS_FOLDER}/.+|{EXTRAS_FOLDER}/probe-[0-9a-f]{{8}}")


class Leftover(StrEnum):
    PIECES = "pieces"  # Packs that no index knows, from interrupted uploads.
    REMAINS = "remains"  # Data of deleted files inside packs that are still needed.
    EXTRAS = "extras"  # Sealed files of snapshots that are gone.
    COPIES = "copies"  # The same object uploaded twice.
    UNKNOWN = "unknown"  # Files that Burrow did not put there.
    RECORDS = "records"  # Snapshots that another program made.
    FOLDERS = "folders"  # Folders that Burrow did not make.


@dataclass
class _Inventory:
    objects: dict[Leftover, list[tuple[str, StoredObject]]]
    unknown_folders: dict[tuple[str, ...], str]
    needed_count: int = 0
    needed_bytes: int = 0


@dataclass(frozen=True)
class LeftoverReport:
    """What a scan found. Only this may be deleted afterwards."""

    items: tuple[dict[str, Any], ...]
    needed_count: int
    needed_bytes: int
    object_ids: Mapping[Leftover, frozenset[str]] = field(repr=False)
    foreign_snapshots: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {"items": self.items, "count": self.needed_count, "size": self.needed_bytes}


class _Layout:
    """Which names Burrow and restic give to files and folders in the cloud."""

    def __init__(self, state: VaultState) -> None:
        repository = re.escape(state.location.repository)
        kinds = "|".join(IN_CLOUD)
        self.pack = re.compile(rf"{repository}/data/[0-9a-f]{{2}}/([0-9a-f]{{64}})")
        self.extra = re.compile(rf"{EXTRAS_FOLDER}/(?:{kinds})/([0-9a-f]{{64}})")
        self.file = re.compile(
            rf"{repository}/(config|(keys|index|snapshots|locks)/[0-9a-f]{{64}})"
            rf"|{self.pack.pattern}|{self.extra.pattern}"
        )
        self.folder = re.compile(
            rf"{repository}(/(data(/[0-9a-f]{{2}})?|index|keys|snapshots|locks))?"
            rf"|{EXTRAS_FOLDER}(/({kinds}))?"
        )


def _open_path(repository: Repository, path: Iterable[str]) -> tuple[str, bool]:
    """The plain path, and whether every part of it was locked with this vault's keys."""
    path = list(path)
    opened = [repository.crypt.open_name(name) for name in path]
    names = [
        plain if plain and plain.isprintable() else locked
        for plain, locked in zip(opened, path, strict=True)
    ]
    return "/".join(names), None not in opened


def _take_inventory(work: Work) -> _Inventory:
    vault, repository = work.vault, work.vault.repository
    work.step("Going through everything in the vault's folder in Drive", unit="files")
    folders: dict[tuple[str, ...], str] = {}
    listed = repository.storage.walk([], work.progress, folders)
    needed_packs = _find_needed_packs(work)

    layout = _Layout(vault.state)
    inventory = _Inventory({kind: [] for kind in Leftover}, {})
    by_path: dict[str, list[StoredObject]] = {}
    for locked_path, item in listed:
        path, is_ours = _open_path(repository, locked_path)
        if is_ours and layout.file.fullmatch(path):
            by_path.setdefault(path, []).append(item)
        else:
            is_known = is_ours and _FORMER.fullmatch(path)
            kind = Leftover.EXTRAS if is_known else Leftover.UNKNOWN
            inventory.objects[kind].append((path, item))
    for path, items in by_path.items():
        pack, extra = layout.pack.fullmatch(path), layout.extra.fullmatch(path)
        if pack and pack[1] not in needed_packs:
            inventory.objects[Leftover.PIECES] += [(path, item) for item in items]
        elif extra and extra[1] not in vault.catalog.snapshots:
            inventory.objects[Leftover.EXTRAS] += [(path, item) for item in items]
        else:
            kept = _choose_copy(repository, items, pack and pack[1])
            inventory.objects[Leftover.COPIES] += [
                (path, item) for item in items if item not in kept
            ]
            inventory.needed_count += len(kept)
            inventory.needed_bytes += sum(item.size for item in kept)
    inventory.unknown_folders = {
        locked_path: folder_id
        for locked_path, folder_id in folders.items()
        if not layout.folder.fullmatch(_open_path(repository, locked_path)[0])
    }
    return inventory


def _find_needed_packs(work: Work) -> set[str]:
    repository = work.vault.repository
    repository.forget_indexes()
    index_ids = repository.index_ids()
    work.step("Reading the vault's indexes", total=len(index_ids), unit="indexes")
    packs: set[str] = set()
    for count, index_id in enumerate(index_ids, 1):
        packs.update(place.pack for _, place in repository.read_index(index_id))
        work.check_cancelled()
        work.progress(count)
    return packs | repository.tree_packs()


def _choose_copy(
    repository: Repository, items: list[StoredObject], pack: str | None
) -> list[StoredObject]:
    """Of several copies, the one that was verified stays, or else the newest."""
    if len(items) == 1:
        return items
    if not pack:
        return [max(items, key=lambda item: item.created)]
    noted = repository.packs.get(pack)
    verified = [item for item in items if noted and item.id == noted.object_id]
    return verified or items  # Without a verified one, none of them is called superfluous.


@dataclass(frozen=True)
class ScanLeftovers(Job):
    name: ClassVar[str] = "scan-leftovers"
    changes_files: ClassVar[bool] = False

    def run(self, work: Work) -> None:
        vault = work.vault
        vault.leftovers = None
        refresh(work)
        inventory = _take_inventory(work)
        work.engine.remove_stale_locks()
        work.step("Looking for remains of deleted files")
        result = work.engine.run("prune", "--dry-run", "--max-unused", "0")
        work.check_cancelled()
        if not result.ok:
            raise BurrowError("The scan could not be completed: {detail}", detail=result.summary)
        items = [
            {
                "kind": kind,
                "count": len(objects),
                "size": sum(item.size for _, item in objects),
                "examples": [p for p, _ in objects[:5]] if kind == Leftover.UNKNOWN else [],
            }
            for kind, objects in inventory.objects.items()
        ]
        count, size = _read_unused_data(result.output)
        items.append({"kind": Leftover.REMAINS, "count": count, "size": size, "examples": []})
        catalog = vault.catalog
        foreign = catalog.foreign_snapshots()
        days = [catalog.snapshots[snapshot].time[:10] for snapshot in foreign[:5]]
        items.append({"kind": Leftover.RECORDS, "count": len(foreign), "size": 0, "examples": days})
        folder_count = len(inventory.unknown_folders)
        items.append({"kind": Leftover.FOLDERS, "count": folder_count, "size": 0, "examples": []})
        vault.leftovers = LeftoverReport(
            tuple(item for item in items if item["count"]),
            inventory.needed_count,
            inventory.needed_bytes,
            {
                kind: frozenset(item.id for _, item in objects)
                for kind, objects in inventory.objects.items()
            },
            tuple(foreign),
        )


def _read_unused_data(output: bytes) -> tuple[int, int]:
    found = re.search(rb"total prune:\s+(\d+) blobs / ([\d.]+) (\w+)", output)
    if not found:
        return 0, 0
    return int(found[1]), int(float(found[2]) * 1024 ** _UNITS.index(found[3].decode()))


@dataclass(frozen=True)
class DeleteLeftovers(Job):
    """Looks again, and deletes only what was shown and is still not needed."""

    name: ClassVar[str] = "delete-leftovers"
    kinds: frozenset[Leftover] = frozenset()

    def run(self, work: Work) -> Message | None:
        vault = work.vault
        shown, vault.leftovers = vault.leftovers, None
        if not shown:
            return None
        refresh(work)
        inventory = _take_inventory(work)
        work.engine.remove_stale_locks()
        count, size = self._delete_objects(work, shown, inventory)
        if self.kinds & {Leftover.UNKNOWN, Leftover.FOLDERS}:
            self._delete_empty_folders(work, inventory)
        if Leftover.RECORDS in self.kinds:
            count += self._forget_foreign_snapshots(work, shown)
        by_restic = {Leftover.PIECES, Leftover.REMAINS, Leftover.RECORDS} & self.kinds
        if by_restic:
            delete_unused_pieces(work, "0" if Leftover.REMAINS in self.kinds else "unlimited")
            for item in shown.items:
                if item["kind"] in by_restic - {Leftover.RECORDS}:
                    count += item["count"]
                    size += item["size"]
        forget_deleted_packs(work)
        refresh(work)
        synchronize_extras(work)
        return message(
            "{count:leftover|leftovers} deleted from Drive, which freed about {size:size}."
            " The files in your list were not touched.",
            count=count,
            size=size,
        )

    def _delete_objects(
        self, work: Work, shown: LeftoverReport, inventory: _Inventory
    ) -> tuple[int, int]:
        repository = work.vault.repository
        chosen = [
            (kind, path, item)
            for kind in (Leftover.EXTRAS, Leftover.COPIES, Leftover.UNKNOWN)
            if kind in self.kinds
            for path, item in inventory.objects[kind]
            if item.id in shown.object_ids[kind]
        ]
        work.step("Deleting leftovers from Drive", total=len(chosen), unit="files")
        count = size = 0
        for kind, path, item in chosen:
            work.check_cancelled()
            if kind == Leftover.COPIES and not self._other_copy_is_intact(work, path, item):
                work.vault.note("copies: the other one did not open, both stay")
                continue
            repository.storage.delete(item.id)
            count += 1
            size += item.size
            work.progress(count)
        return count, size

    @staticmethod
    def _other_copy_is_intact(work: Work, path: str, item: StoredObject) -> bool:
        """Does the copy that would stay still open to what its name says?"""
        repository = work.vault.repository
        layout = _Layout(work.vault.state)
        if layout.pack.fullmatch(path):
            return True  # The one that stays was verified by hash.
        others = [o for o in repository.storage.find(repository.lock_path(path)) if o.id != item.id]
        if not others:
            return False
        try:
            content = repository.open_object(max(others, key=lambda other: other.created))
        except (OSError, MissingError, DamagedError):
            return False
        if layout.extra.fullmatch(path):
            return True
        name = path.removeprefix(repository.path_of(""))
        if name == "config":
            return content == repository.repository_file("config")
        return hashlib.sha256(content).hexdigest() == path[-64:]

    @staticmethod
    def _delete_empty_folders(work: Work, inventory: _Inventory) -> None:
        storage = work.vault.repository.storage
        still_there = [path for path, _ in storage.walk([])]
        for folder in sorted(inventory.unknown_folders, key=len, reverse=True):
            if not any(path[: len(folder)] == folder for path in still_there):
                storage.delete(inventory.unknown_folders[folder])

    @staticmethod
    def _forget_foreign_snapshots(work: Work, shown: LeftoverReport) -> int:
        foreign = set(work.vault.catalog.foreign_snapshots()) & set(shown.foreign_snapshots)
        if not foreign:
            return 0
        result = work.engine.run("forget", *foreign)
        if not result.ok:
            raise BurrowError("Deleting failed: {detail}", detail=result.summary)
        return len(foreign)


@dataclass(frozen=True)
class RecoverLeftovers(Job):
    """Brings back files that no record leads to any more."""

    name: ClassVar[str] = "recover-leftovers"
    changes_files: ClassVar[bool] = False
    target: str = ""

    def run(self, work: Work) -> Message:
        refresh(work)
        inventory = _take_inventory(work)
        os.makedirs(self.target)
        try:
            fetched, incomplete = self._fetch_unknown(work, inventory.objects[Leftover.UNKNOWN])
            lost, places = self._find_lost_files(work, bool(inventory.objects[Leftover.PIECES]))
            whole = [n for n in lost if all(part in places for part in n.part_ids)]
            incomplete += len(lost) - len(whole)
            self._require_room(sum(node.size for node in whole))
            written = self._write_lost_files(work, whole, places)
            fetched += written
            incomplete += len(whole) - written
        except BurrowError:
            _remove_empty_folders(self.target)
            raise
        if not fetched:
            _remove_empty_folders(self.target)
            raise BurrowError("Nothing among the leftovers in Drive could be brought back.")
        return message(
            '{count:file|files} brought back into "{folder}".'
            "{incomplete:optional: %n incomplete or unreadable, those could not be recovered.}"
            ' Add what you want to keep with "Upload folder", then clean up the leftovers.',
            count=fetched,
            folder=self.target,
            incomplete=incomplete,
        )

    def _fetch_unknown(
        self, work: Work, objects: list[tuple[str, StoredObject]]
    ) -> tuple[int, int]:
        total = sum(item.size for _, item in objects)
        work.step("Downloading unknown files", total=total, unit="bytes")
        fetched = incomplete = received = 0
        for path, item in objects:
            file = self._place_for("unknown", path)
            if not item.md5:  # A Google document has no bytes of its own to fetch.
                incomplete += 1
                continue
            try:
                os.makedirs(os.path.dirname(file), exist_ok=True)
                with open(f"{file}.part", "wb") as output:
                    storage = work.vault.repository.storage
                    for data in storage.read(item.id, 0, item.size) if item.size else ():
                        work.check_cancelled()
                        output.write(data)
                        received += len(data)
                        work.progress(received)
                os.replace(f"{file}.part", file)
                self._open_if_ours(work, file, item.size)
                fetched += 1
            except (OSError, MissingError) as error:
                work.vault.note(f"recover: {type(error).__name__}")
        return fetched, incomplete

    @staticmethod
    def _open_if_ours(work: Work, file: str, size: int) -> None:
        if size >= _LARGEST_LOCKED_FILE:
            return
        content = read_bytes(file)
        if content.startswith(MAGIC):
            # Locked with other keys: it stays as it is.
            with contextlib.suppress(DamagedError):
                write_whole(file, work.vault.repository.crypt.open_object(content))

    def _find_lost_files(
        self, work: Work, has_unknown_packs: bool
    ) -> tuple[list[FileNode], dict[str, Place]]:
        vault = work.vault
        if has_unknown_packs:
            work.engine.remove_stale_locks()
            work.step("Reading pieces that belong to nothing", unit="pieces")
            work.engine.follow("repair", "index", on_progress=work.progress)
        work.step("Looking for lost files", unit="folders")
        search = LostFileSearch(vault.repository, work.progress, lambda: work.is_cancelled)
        lost = search.run(ignored_snapshots=vault.catalog.foreign_snapshots())
        work.check_cancelled()
        wanted = {part_id for node in lost for part_id in node.part_ids}
        return lost, vault.repository.known_places_of(wanted)

    def _require_room(self, needed: int) -> None:
        free = shutil.disk_usage(self.target).free
        if needed and needed > free - KEPT_FREE:
            raise BurrowError(
                "Drive {disk} has too little room: {needed:size} needed, {free:size} free."
                " Choose a larger one.",
                disk=self.target[:2],
                needed=needed,
                free=free,
            )

    def _write_lost_files(
        self, work: Work, nodes: list[FileNode], places: Mapping[str, Place]
    ) -> int:
        total = sum(node.size for node in nodes)
        work.step("Downloading the files that were found", total=total, unit="bytes")
        lock = threading.Lock()
        received = 0

        def write(target: tuple[str, FileNode]) -> bool:
            nonlocal received
            file, node = target
            part = f"{file}.part"
            try:
                os.makedirs(os.path.dirname(file), exist_ok=True)
                with open(part, "wb") as output:
                    for data in work.vault.repository.read_content(
                        node.part_ids, places, lambda: work.is_cancelled
                    ):
                        output.write(data)
                        with lock:
                            received += len(data)
                            work.progress(received)
                if not work.is_cancelled:
                    os.replace(part, file)  # It gets its name only when it is whole.
                    modified = to_timestamp(node.modified)
                    os.utime(file, (modified, modified))
                    return True
            except (OSError, ValueError, MissingError, DamagedError) as error:
                work.vault.note(f"recover: {type(error).__name__}")
            remove_if_there(part)
            return False

        with ThreadPoolExecutor(4) as pool:
            written = sum(pool.map(write, self._name_lost_files(nodes)))
        if work.is_cancelled:
            raise CancelledError
        return written

    def _name_lost_files(self, nodes: Collection[FileNode]) -> list[tuple[str, FileNode]]:
        """Older versions of the same file get a number."""
        used: set[str] = set()
        named = []
        for node in nodes:
            wanted = self._place_for("recovered", node.path[1:])
            stem, extension = os.path.splitext(wanted)
            file, number = wanted, 1
            while file.lower() in used:
                number += 1
                file = f"{stem} ({number}){extension}"
            used.add(file.lower())
            # Without this prefix, Windows refuses long paths.
            named.append((f"\\\\?\\{os.path.abspath(file)}", node))
        return named

    def _place_for(self, folder: str, path: str) -> str:
        names = [_WINDOWS_FORBIDS.sub("_", name) or "_" for name in path.split("/")]
        return os.path.join(self.target, folder, *names)


def folder_name_for_recovery() -> str:
    return f"Burrow recovered {time.strftime('%Y-%m-%d %H.%M.%S')}"


def _remove_empty_folders(top: str) -> None:
    for folder, _, _ in os.walk(top, topdown=False):
        try:
            os.rmdir(folder)
        except OSError:
            continue
