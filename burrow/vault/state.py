"""What Burrow remembers about a vault. All of it lies in the key file, behind the password."""

from dataclasses import asdict, dataclass, field, fields
from typing import Any, Self


@dataclass(frozen=True)
class VaultKeys:
    restic: str
    crypt_password: str
    crypt_salt: str


@dataclass(frozen=True)
class VaultLocation:
    """Names in the cloud. A vault keeps the names it was created with."""

    folder: str = "Burrow"
    repository: str = "repository"


@dataclass(frozen=True)
class Preferences:
    blur_previews: bool = True
    show_as_grid: bool = True
    buffer_folder: str = ""
    buffer_gb: int = 100


@dataclass(frozen=True)
class KeptFolder:
    """What came out when it was last looked at."""

    checked: str = ""
    problem: str = ""
    # The user said that unusually many changes are all right, until they are uploaded.
    changes_accepted: bool = False


@dataclass(frozen=True)
class SmallCopy:
    """A video that was made smaller here while Drive keeps the original."""

    size: int
    sha256: str
    # Size and time of the original in Drive. The last one belongs to the small file. There are more
    # if the small file was edited, uploaded and made smaller once again.
    originals: tuple[tuple[int, str], ...]


@dataclass
class VaultState:
    """Values are replaced and never changed in place, so any thread can save at any time."""

    keys: VaultKeys
    drive: dict[str, str]
    account: str = ""
    location: VaultLocation = field(default_factory=VaultLocation)
    preferences: Preferences = field(default_factory=Preferences)
    # Keys of another backup that are only kept for the recovery sheet.
    second_backup: dict[str, str] | None = None

    # Folders and files the user added, and what was taken off the list below them.
    sources: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()

    # Folders whose new and changed files go up by themselves, and when that worked or failed.
    kept: dict[str, KeptFolder] = field(default_factory=dict)
    keep_runs: tuple[tuple[str, bool], ...] = ()
    # The message about the last run, if it failed.
    keep_failure: dict[str, Any] | None = None

    # Megabytes a second, 0 for no limit.
    upload_limit: float = 1.0
    # Megabytes a second the line reached when a video was last watched, in bytes.
    line_speed: float = 0.0

    # An upload that was interrupted goes on at the next start; a cancelled one is taken back.
    unfinished: tuple[str, ...] = ()
    cleanup_pending: bool = False
    upload_started: float = 0.0
    snapshots_before_upload: tuple[str, ...] = ()

    # Videos the user agreed to replace with a smaller version, with the size and time they had
    # then. What is still listed at the next start goes on.
    shrinking: dict[str, tuple[int, int]] = field(default_factory=dict)

    # Those of them that are only replaced if Drive has the original then.
    originals_in_drive: tuple[str, ...] = ()
    # Noted before the file here is replaced, so the small one is never taken for a new version.
    smaller: dict[str, SmallCopy] = field(default_factory=dict)

    # For earlier versions: the time that has passed as far as Burrow saw it, when it last looked,
    # and for each snapshot that replaced some, how much of that time had passed then.
    time_seen: float = 0.0
    time_noted: float = 0.0
    replaced_at: dict[str, float] = field(default_factory=dict)

    # A deletion the user confirmed. It goes on at the next start if Burrow was closed before.
    removing: tuple[str, ...] = ()
    removing_from_list: tuple[str, ...] = ()

    # Snapshots whose pieces were compared by hash, with the day of the last check.
    verified: dict[str, str] = field(default_factory=dict)
    damaged_files: frozenset[str] = frozenset()
    damaged_packs: tuple[str, ...] = ()

    # Without its config and key file a repository can never be opened, so copies are kept here.
    repository_files: dict[str, str] = field(default_factory=dict)
    repository_hashes: dict[str, str] = field(default_factory=dict)

    # Snapshots whose sealed files are complete in the cloud.
    snapshots_with_extras: tuple[str, ...] = ()
    disk_serials: dict[str, int] = field(default_factory=dict)
    file_ids_recorded: bool = False
    # Set once the user agreed, or when there was nothing old to begin with.
    prune_old_versions: bool = False

    def to_json(self) -> dict[str, Any]:
        return {**asdict(self), "damaged_files": sorted(self.damaged_files)}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Self:
        known = {item.name for item in fields(cls)}
        values: dict[str, Any] = {
            name: tuple(value) if isinstance(value, list) else value
            for name, value in data.items()
            if name in known
        }
        values["shrinking"] = {
            file: (size, time) for file, (size, time) in data.get("shrinking", {}).items()
        }
        values["smaller"] = {
            path: SmallCopy(
                known["size"], known["sha256"], tuple((s, m) for s, m in known["originals"])
            )
            for path, known in data.get("smaller", {}).items()
        }
        values["kept"] = {f: KeptFolder(**known) for f, known in data.get("kept", {}).items()}
        values["keep_runs"] = tuple((when, ok) for when, ok in data.get("keep_runs", ()))
        values["damaged_files"] = frozenset(data.get("damaged_files", ()))
        values["keys"] = VaultKeys(**data["keys"])
        values["location"] = VaultLocation(**data["location"])
        values["preferences"] = Preferences(**data["preferences"])
        return cls(**values)
