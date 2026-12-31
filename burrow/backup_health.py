"""Did the other computer make its backup last night? Asked with a command from the settings.

The command prints JSON, and nothing here starts or changes a backup:

    {"runs": [{"time": "2026-01-31T03:09:00", "ok": true}]}

``runs`` are the attempts of about the last week in any order. A time without an offset is the time
of this computer. What is missing counts as a problem, never as good news.
"""

import json
import subprocess
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from itertools import pairwise
from typing import Any, NamedTuple

from .messages import Message, message
from .settings import OtherBackup
from .windows import start_process

_TIMEOUT = 60
_CHECK_EVERY = 1800
_TRY_AGAIN_AFTER = 300
# A backup every night, which may take a few hours more than the one before.
_LONGEST_PAUSE = timedelta(hours=30)
_REMEMBERED = timedelta(days=7)
_CLOCKS_DIFFER = timedelta(hours=1)


class HealthState(StrEnum):
    GOOD = "good"
    WARNING = "warning"  # The last night was fine, but one before it was not.
    PROBLEM = "problem"


@dataclass(frozen=True)
class BackupHealth:
    state: HealthState
    lines: tuple[Message, ...]

    def to_json(self) -> dict[str, Any]:
        return {"state": self.state, "lines": [line.to_json() for line in self.lines]}


class Run(NamedTuple):
    time: datetime
    ok: bool


def assess(runs: Iterable[Run], now: datetime) -> BackupHealth:
    # A time in the future proves nothing and would hide every missed night until then.
    runs = [run for run in runs if run.time <= now + _CLOCKS_DIFFER]
    good = sorted(run.time for run in runs if run.ok)
    failed = [run.time for run in runs if not run.ok]
    if not good:
        text = message("There is no record of a backup that worked.")
        return BackupHealth(HealthState.PROBLEM, (text,))
    last = good[-1]
    lines = [message("Last backup {time:when}", time=last.isoformat())]
    is_late = now - last > _LONGEST_PAUSE
    if any(when > last for when in failed):
        lines.append(message("The backup {time:when} failed.", time=max(failed).isoformat()))
    elif is_late:
        lines.append(message("The last night has no backup."))
    if len(lines) > 1:
        return BackupHealth(HealthState.PROBLEM, tuple(lines))
    missed = [
        message(
            "A night was missed: no backup between {start:when} and {end:when}.",
            start=start.isoformat(),
            end=end.isoformat(),
        )
        for start, end in pairwise(good)
        if end - start > _LONGEST_PAUSE and now - end < _REMEMBERED
    ]
    state = HealthState.WARNING if missed else HealthState.GOOD
    return BackupHealth(state, (*lines, *missed))


def ask_for_runs(command: Sequence[str]) -> list[Run]:
    """Raises OSError or ValueError if there is no usable answer."""
    process = start_process(list(command))
    try:
        output, _ = process.communicate(timeout=_TIMEOUT)
    except subprocess.TimeoutExpired as error:
        process.kill()
        process.communicate()
        raise OSError("no answer") from error
    if process.returncode:
        raise OSError(f"code {process.returncode}")
    try:
        return [_read_run(run) for run in json.loads(output)["runs"]]
    except (KeyError, TypeError) as error:
        raise ValueError("not the expected JSON") from error


def _read_run(run: dict[str, Any]) -> Run:
    when = datetime.fromisoformat(run["time"])
    if when.tzinfo:
        when = when.astimezone().replace(tzinfo=None)
    return Run(when, run["ok"] is True)


class BackupWatch:
    """Asks now and then, in the background."""

    def __init__(self) -> None:
        self.health: BackupHealth | None = None
        self._next_check = 0.0
        self._is_checking = False

    def check_soon(self) -> None:
        self._next_check = 0

    def check_if_due(self, backup: OtherBackup | None) -> None:
        if not backup or not backup.health_command:
            return
        if self._is_checking or time.time() < self._next_check:
            return
        self._is_checking = True
        threading.Thread(target=self._check, args=(backup.health_command,), daemon=True).start()

    def _check(self, command: Sequence[str]) -> None:
        pause = _CHECK_EVERY
        try:
            self.health = assess(ask_for_runs(command), datetime.now())
        except (OSError, ValueError) as error:
            text = message(
                "The state of the backup could not be read ({detail}).", detail=str(error)[:80]
            )
            self.health = BackupHealth(HealthState.PROBLEM, (text,))
            pause = _TRY_AGAIN_AFTER
        finally:
            self._next_check = time.time() + pause
            self._is_checking = False
