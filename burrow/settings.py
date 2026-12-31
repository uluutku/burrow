"""Settings that are needed before the vault is open, or that say nothing about it."""

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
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
class KeepSchedule:
    """When the kept folders are backed up.

    It lies here and not in the vault, so that the lock screen can say that a backup is waiting.
    Which folders these are stands only in the vault.
    """

    is_on: bool = False
    # Times of day. The window may go past midnight.
    start: str = "01:00"
    end: str = "07:00"
    # Megabytes a second, 0 for no limit.
    limit: float = 0.0
    is_paused: bool = False
    # Whether the vault stays open until the backup of the night is done.
    stays_unlocked: bool = False
    # Windows are named by their beginning. In a used one the backup ran, and a closed one needs
    # nothing more.
    used_window: float = 0.0
    closed_window: float = 0.0

    def __post_init__(self) -> None:
        for time_of_day in (self.start, self.end):
            # A mistake must show here and not in the middle of the night.
            datetime.strptime(time_of_day, "%H:%M")

    def is_due(self, now: float) -> bool:
        """In the window, or after one that passed while the vault was locked."""
        window = self.last_start(now)
        if self.closed_window >= window:
            return False
        return now < self.end_of(window) or self.used_window < window

    def last_start(self, now: float) -> float:
        start = _at(self.start, now)
        return start if start <= now else _at(self.start, now, days=-1)

    def next_start(self, now: float) -> float:
        start = _at(self.start, now)
        return start if start > now else _at(self.start, now, days=1)

    def end_of(self, start: float) -> float:
        end = _at(self.end, start)
        return end if end > start else _at(self.end, start, days=1)


def _at(time_of_day: str, moment: float, days: int = 0) -> float:
    """This time on the day of that moment, or some days away from it."""
    hour, minute = map(int, time_of_day.split(":"))
    day = datetime.fromtimestamp(moment) + timedelta(days=days)
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()


@dataclass(frozen=True)
class Settings:
    # Empty for the language of Windows.
    language: str = ""
    other_backup: OtherBackup | None = None
    keeping: KeepSchedule = field(default_factory=KeepSchedule)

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
            keeping = KeepSchedule(**stored.get("keeping", {}))
            return cls(stored.get("language", ""), other, keeping)
        except (OSError, ValueError, TypeError, KeyError):
            return cls()

    def save(self, path: str) -> None:
        write_whole(path, json.dumps(asdict(self), ensure_ascii=False, indent=2).encode())
