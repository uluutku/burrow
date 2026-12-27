"""Sealed files beside the repository that make the app quick.

For every snapshot four of them lie in the cloud: the list of names, the positions of the parts of
its videos, one preview picture per video and several frames per video. On this computer the last
three are kept as one file per video. All of them can be rebuilt, and the vault does not need them.
"""

import json
import os
from collections.abc import Collection, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from enum import StrEnum

from ..files import read_bytes, remove_if_there, write_whole
from ..messages import DamagedError, MissingError
from .packs import PackRecord
from .part_map import PartMap
from .repository import Repository
from .sealing import Sealer, bundle, unbundle

FOLDER = "extras"


class Kind(StrEnum):
    NAMES = "names"
    MAPS = "maps"
    PREVIEWS = "previews"
    FRAMES = "frames"
    # Only on this computer:
    FILE_IDS = "file-ids"
    NOTES = "notes"


IN_CLOUD = (Kind.NAMES, Kind.MAPS, Kind.PREVIEWS, Kind.FRAMES)
_PACKS_ENTRY = "packs"


@dataclass(frozen=True)
class VideoInfo:
    duration: float = 0.0
    width: int = 0
    height: int = 0
    codec: str = ""
    frames_per_second: float = 0.0


class Extras:
    def __init__(self, folder: str, sealer: Sealer, repository: Repository) -> None:
        self._folder = folder
        self._sealer = sealer
        self._repository = repository

    # ---------------------------------------------------------------- on this computer

    def path(self, kind: Kind, name: str = "") -> str:
        return os.path.join(self._folder, kind, name)

    def has(self, kind: Kind, name: str) -> bool:
        return os.path.exists(self.path(kind, name))

    def names(self, kind: Kind) -> list[str]:
        folder = self.path(kind)
        return os.listdir(folder) if os.path.isdir(folder) else []

    def read(self, kind: Kind, name: str) -> bytes | None:
        """None when it is not here or damaged, since it can be rebuilt either way."""
        try:
            return self._sealer.unseal(read_bytes(self.path(kind, name)))
        except (OSError, DamagedError):
            return None

    def write(self, kind: Kind, name: str, data: bytes) -> None:
        write_whole(self.path(kind, name), self._sealer.seal(data))

    def keep_only(self, kind: Kind, names: Collection[str]) -> None:
        for name in self.names(kind):
            if name not in names:
                remove_if_there(self.path(kind, name))

    # ---------------------------------------------------------------- pictures

    def write_preview(self, key: str, info: VideoInfo, picture: bytes) -> None:
        self.write(
            Kind.PREVIEWS,
            key,
            bundle({"info": json.dumps(asdict(info)).encode(), "picture": picture}),
        )

    def read_preview(self, key: str) -> tuple[VideoInfo, bytes] | None:
        data = self.read(Kind.PREVIEWS, key)
        try:
            items = unbundle(data or b"")
            return VideoInfo(**json.loads(items["info"])), items["picture"]
        except (DamagedError, KeyError, ValueError, TypeError):
            return None

    def write_frames(self, key: str, frames: Iterable[bytes]) -> None:
        self.write(Kind.FRAMES, key, bundle({str(i): frame for i, frame in enumerate(frames)}))

    def read_frames(self, key: str) -> list[bytes]:
        data = self.read(Kind.FRAMES, key)
        return list(unbundle(data).values()) if data else []

    # ---------------------------------------------------------------- positions of video parts

    def write_map(self, key: str, part_map: PartMap) -> None:
        self.write(Kind.MAPS, key, part_map.to_bytes())

    def read_map(self, key: str, snapshot: str) -> PartMap | None:
        """Noted at upload time on this computer, otherwise fetched from the cloud."""
        data = self.read(Kind.MAPS, key)
        if data is None and self.fetch(Kind.MAPS, snapshot):
            data = self.read(Kind.MAPS, key)
        try:
            return PartMap.from_bytes(data) if data else None
        except DamagedError:
            return None

    # ---------------------------------------------------------------- in the cloud

    def _cloud_path(self, kind: Kind, snapshot: str) -> str:
        return f"{FOLDER}/{kind}/{snapshot}"

    def read_names(self, snapshot: str) -> bytes | None:
        """The sealed list of a snapshot, from here or else from the cloud."""
        here = self.read(Kind.NAMES, snapshot)
        if here is not None:
            return here
        try:
            data = self._sealer.unseal(self._repository.get(self._cloud_path(Kind.NAMES, snapshot)))
        except (OSError, MissingError, DamagedError):
            return None
        self.write(Kind.NAMES, snapshot, data)
        return data

    def fetch(self, kind: Kind, snapshot: str) -> bool:
        """Unpacks what the cloud has for the videos of a snapshot."""
        try:
            sealed = self._repository.get(self._cloud_path(kind, snapshot))
            items = unbundle(self._sealer.unseal(sealed))
        except (MissingError, DamagedError):
            return False
        packs = json.loads(items.pop(_PACKS_ENTRY, b"{}"))
        self._repository.packs.add_missing({k: PackRecord(*r) for k, r in packs.items()})
        for key, data in items.items():
            self.write(kind, key, data)
        return True

    def _collect(self, kind: Kind, snapshot: str, keys: Collection[str]) -> bytes | None:
        """What belongs into the cloud for a snapshot, None as long as it is not complete."""
        if kind == Kind.NAMES:
            return self.read(kind, snapshot)
        items = {key: data for key in keys if (data := self.read(kind, key)) is not None}
        if not items or (kind != Kind.MAPS and len(items) < len(keys)):
            return None
        if kind == Kind.MAPS:
            packs = {pack for data in items.values() for pack in PartMap.from_bytes(data).packs}
            records = {p: record for p in packs if (record := self._repository.packs.get(p))}
            items[_PACKS_ENTRY] = json.dumps(records).encode()
        return bundle(items)

    def upload(self, kind: Kind, snapshot: str, keys: Collection[str]) -> None:
        """Replaces the file of a snapshot in the cloud."""
        data = self._collect(kind, snapshot, keys)
        if data is None:
            return
        path = self._cloud_path(kind, snapshot)
        old = self._repository.storage.find(self._repository.lock_path(path))
        self._repository.put(path, self._sealer.seal(data))
        for item in old:
            self._repository.storage.delete(item.id)

    def synchronize(self, keys_by_snapshot: Mapping[str, Collection[str]]) -> None:
        """Every snapshot gets its files in the cloud; files of snapshots that are gone go too."""

        def synchronize_kind(kind: Kind) -> None:
            there = dict(self._repository.list_folder(f"{FOLDER}/{kind}"))
            for snapshot in keys_by_snapshot.keys() - there.keys():
                self.upload(kind, snapshot, keys_by_snapshot[snapshot])
            for snapshot in there.keys() - keys_by_snapshot.keys():
                self._repository.storage.delete(there[snapshot].id)

        # Made first, or four threads would each make one.
        self._repository.storage.make_folder(self._repository.lock_path(FOLDER))
        with ThreadPoolExecutor(len(IN_CLOUD)) as pool:
            list(pool.map(synchronize_kind, IN_CLOUD))
