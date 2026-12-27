"""Reading the list, and keeping the sealed files beside the repository complete."""

from dataclasses import dataclass
from typing import ClassVar

from ..messages import DamagedError, MissingError
from ..vault.extras import Kind
from ..worker import Job, Work


@dataclass(frozen=True)
class Refresh(Job):
    name: ClassVar[str] = "refresh"
    needs_engine: ClassVar[bool] = False
    keeps_awake: ClassVar[bool] = False
    can_be_dropped: ClassVar[bool] = True

    def run(self, work: Work) -> None:
        refresh(work)
        extras_are_complete = set(work.vault.catalog.snapshots) == set(
            work.vault.state.snapshots_with_extras
        )
        if not extras_are_complete:
            synchronize_extras(work)
            work.vault.save()
        work.vault.request_previews()


@dataclass(frozen=True)
class ScanDisks(Job):
    name: ClassVar[str] = "scan-disks"
    needs_engine: ClassVar[bool] = False
    keeps_awake: ClassVar[bool] = False
    can_be_dropped: ClassVar[bool] = True
    counts_as_use: ClassVar[bool] = False

    def run(self, work: Work) -> None:
        scan_disks(work)


def refresh(work: Work) -> None:
    """What is in the vault now, and where each file is here."""
    catalog = work.vault.catalog

    def progress(count: int) -> None:
        work.check_cancelled()
        work.progress(count)

    catalog.load(work.step, progress)
    scan_disks(work)
    work.vault.save()


def scan_disks(work: Work) -> None:
    work.vault.catalog.scan_disks(work.step, work.progress)


def synchronize_extras(work: Work) -> None:
    """The vault does not depend on these files, so a failure here is only noted."""
    work.step("Updating the files for a quick start")
    vault = work.vault
    keys_by_snapshot = vault.catalog.video_keys_by_snapshot()
    try:
        vault.extras.synchronize(keys_by_snapshot)
        vault.state.snapshots_with_extras = tuple(sorted(keys_by_snapshot))
    except (OSError, MissingError, DamagedError) as error:
        vault.note(f"extras: {type(error).__name__} {str(error)[:80]}")
    video_keys = {key for keys in keys_by_snapshot.values() for key in keys}
    vault.extras.keep_only(Kind.NAMES, keys_by_snapshot.keys())
    for kind in (Kind.MAPS, Kind.PREVIEWS, Kind.FRAMES):
        vault.extras.keep_only(kind, video_keys)
    originals = {snapshot.original for snapshot in vault.catalog.snapshots.values()}
    vault.extras.keep_only(Kind.FILE_IDS, {*originals, vault.file_ids.FIRST})
    vault.player.buffer.keep_only(video_keys)
