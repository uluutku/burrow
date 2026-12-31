"""Silence is never taken for good news."""

import json
import sys
from datetime import datetime, timedelta

import pytest

from burrow.backup_health import BackupWatch, HealthState, Run, ask_for_runs, assess
from burrow.settings import OtherBackup

from .lab import eventually

_NOW = datetime(2026, 3, 10, 12, 0)


def _night(days_ago: int, ok: bool = True, hour: int = 3) -> Run:
    return Run(datetime(2026, 3, 10, hour, 9) - timedelta(days=days_ago), ok)


@pytest.mark.parametrize(
    ("runs", "state", "lines"),
    [
        ([_night(n) for n in range(7)], HealthState.GOOD, 1),
        ([], HealthState.PROBLEM, 1),
        ([_night(0, ok=False)], HealthState.PROBLEM, 1),
        ([_night(0, ok=False), _night(1)], HealthState.PROBLEM, 2),
        # Tried once more, and then it worked.
        ([_night(0, ok=False), _night(0, hour=5), _night(1)], HealthState.GOOD, 1),
        ([_night(2), _night(3)], HealthState.PROBLEM, 2),
        ([_night(0), _night(2), _night(3)], HealthState.WARNING, 2),
        ([_night(0), *(_night(n) for n in range(1, 8)), _night(10)], HealthState.GOOD, 1),
        ([_night(-30), _night(4)], HealthState.PROBLEM, 2),
    ],
)
def test_assessment(runs: list[Run], state: HealthState, lines: int) -> None:
    health = assess(runs, _NOW)
    assert (health.state, len(health.lines)) == (state, lines)


def _says(text: str, code: int = 0) -> list[str]:
    return [sys.executable, "-c", f"print({text!r}); raise SystemExit({code})"]


def test_command() -> None:
    runs = [{"time": "2026-03-10T03:09:00", "ok": True}, {"time": "2026-03-09T03:09:00Z", "ok": 1}]
    first, second = ask_for_runs(_says(json.dumps({"runs": runs})))
    assert first == Run(datetime(2026, 3, 10, 3, 9), True)
    assert second.time.tzinfo is None
    assert not second.ok


@pytest.mark.parametrize(
    "command",
    [
        _says("no json"),
        _says("{}"),
        _says('{"runs": [{"ok": true}]}'),
        _says('{"runs": []}', code=1),
        ["no-such-program"],
    ],
)
def test_no_answer_is_a_problem(command: list[str]) -> None:
    with pytest.raises((OSError, ValueError)):
        ask_for_runs(command)
    watch = BackupWatch()
    watch.check_if_due(OtherBackup("Mini", (), "", "", tuple(command)))
    assert eventually(lambda: watch.health is not None)
    assert watch.health
    assert watch.health.state == HealthState.PROBLEM


def test_nothing_is_said_without_a_command() -> None:
    watch = BackupWatch()
    watch.check_if_due(None)
    watch.check_if_due(OtherBackup("Mini", (), "", ""))
    assert watch.health is None
