"""Settings that are needed before the vault is open, or that say nothing about it."""

import json
from dataclasses import asdict, dataclass, replace
from typing import Any

from .files import read_bytes, write_whole


@dataclass(frozen=True)
class OtherBackup:
    """A restic backup that another computer makes, shown read-only beside the vault."""

    name: str
    # Prints what ``restic find --json --no-lock '*'`` prints, for example over ssh.
    command: tuple[str, ...]
    # Where the backed up folder lies on the other computer, and how this one sees it.
    folder_there: str
    folder_here: str
    # Optional. Prints when the backup ran lately; backup_health.py says how.
    health_command: tuple[str, ...] = ()


@dataclass(frozen=True)
class Settings:
    # Empty for the language of Windows.
    language: str = ""
    other_backup: OtherBackup | None = None

    @classmethod
    def load(cls, path: str) -> "Settings":
        try:
            stored: dict[str, Any] = json.loads(read_bytes(path))
            other = stored.get("other_backup")
            if other:
                commands = {
                    "command": tuple(other["command"]),
                    "health_command": tuple(other.get("health_command", ())),
                }
                other = OtherBackup(**{**other, **commands})
            return cls(stored.get("language", ""), other)
        except (OSError, ValueError, TypeError, KeyError):
            return cls()

    def save(self, path: str) -> None:
        write_whole(path, json.dumps(asdict(self), ensure_ascii=False, indent=2).encode())

    def with_language(self, language: str) -> "Settings":
        return replace(self, language=language)
