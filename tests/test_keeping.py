"""Folders that are backed up by themselves: only what is new, only at night, and only reading."""

import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime

import pytest

from burrow import catalog, keeping
from burrow.engine.engine import Engine
from burrow.jobs import keep
from burrow.jobs.keep import KeepFolders, KeepProblem
from burrow.messages import BurrowError
from burrow.paths import to_vault
from burrow.settings import KeepSchedule, Settings
from burrow.vault.state import VaultState

from .lab import KB, MB, PASSWORD, Lab, digest, eventually, write

_HOUR = 3600


def _clock(hours_from_now: float) -> str:
    return time.strftime("%H:%M", time.localtime(time.time() + hours_from_now * _HOUR))


NIGHT = {"start": _clock(-1), "end": _clock(3)}
DAY = {"start": _clock(-4), "end": _clock(-2)}


def _write_old(path: str, content: int | bytes) -> str:
    """A file that nobody has touched for a while."""
    write(path, content)
    _age(path, 1000)
    return path


def _age(path: str, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


@pytest.fixture
def share(lab: Lab) -> str:
    folder = lab.path("share")
    _write_old(rf"{folder}\letters\a.bin", 2 * MB)
    _write_old(rf"{folder}\b.bin", MB)
    return folder


@contextmanager
def _at_start_of_upload(action: Callable[[], object]) -> Iterator[list[int]]:
    """Does something right before restic begins to read the files, the first time."""
    original, calls = keep.Uploader._run_backup, []

    def run(self: keep.Uploader, *arguments: object) -> object:
        calls.append(1)
        if len(calls) == 1:
            action()
        return original(self, *arguments)  # type: ignore[arg-type]

    keep.Uploader._run_backup = run  # type: ignore[method-assign, assignment]
    try:
        yield calls
    finally:
        keep.Uploader._run_backup = original  # type: ignore[method-assign]


def _keep(lab: Lab, folder: str, **schedule: object) -> None:
    lab.app.keeping.change(**{**NIGHT, **schedule})
    lab.app.keeping.keep(lab.vault, [folder])


def _keep_a_big_file(lab: Lab, share: str) -> str:
    """Returns while the file is on its way."""
    big, before = _write_old(rf"{share}\big.bin", 300 * MB), lab.cloud_size()
    _keep(lab, share)
    assert eventually(lambda: lab.cloud_size() > before + 40 * MB, 60)
    assert isinstance(lab.vault.worker.current, KeepFolders)
    return big


def _is_done(lab: Lab) -> bool:
    schedule = lab.app.keeping.schedule
    return (
        schedule.closed_window == schedule.last_start(time.time()) and not lab.vault.worker.is_busy
    )


def _run_again(lab: Lab) -> None:
    """As if the next night had come."""
    lab.app.keeping.change(closed_window=0, used_window=0)
    lab.app.keeping._next_try = 0
    assert eventually(lambda: _is_done(lab), 60)
    lab.wait()


def _health(lab: Lab) -> dict:
    return lab.api.get_state()["keeping"]["health"]


def _snapshot(folder: str) -> dict[str, tuple[int, int, str]]:
    return {
        os.path.join(place, name): (
            os.stat(os.path.join(place, name)).st_size,
            os.stat(os.path.join(place, name)).st_mtime_ns,
            digest(os.path.join(place, name)),
        )
        for place, _, names in os.walk(folder)
        for name in names
    }


# ---------------------------------------------------------------- the clock


def _moment(day: int, hour: int, minute: int = 0) -> float:
    return datetime(2026, 3, day, hour, minute).timestamp()


def test_window() -> None:
    schedule = KeepSchedule(is_on=True, start="23:00", end="05:00", used_window=_moment(9, 23))
    assert schedule.last_start(_moment(10, 2)) == _moment(9, 23)
    assert schedule.end_of(_moment(9, 23)) == _moment(10, 5)
    assert schedule.next_start(_moment(10, 2)) == _moment(10, 23)
    assert schedule.is_due(_moment(10, 2))
    # It had its night, and the next one is not far.
    assert not schedule.is_due(_moment(10, 6))
    assert schedule.is_due(_moment(10, 23, 1))
    # Locked during the whole night: made up for by day.
    assert schedule.is_due(_moment(11, 12))
    done = replace(schedule, closed_window=_moment(10, 23))
    assert not done.is_due(_moment(11, 1))
    assert not done.is_due(_moment(11, 12))


def test_mistake_in_the_settings_file(tmp_path: object) -> None:
    with pytest.raises(ValueError, match="25"):
        KeepSchedule(start="25:99")
    path = os.path.join(str(tmp_path), "settings.json")
    Settings(keeping=KeepSchedule(is_on=True, start="02:30", limit=1.5)).save(path)
    assert Settings.load(path).keeping == KeepSchedule(is_on=True, start="02:30", limit=1.5)


def test_state_survives_the_key_file(lab: Lab, share: str) -> None:
    _keep(lab, share)
    assert eventually(lambda: _is_done(lab), 60)
    state = lab.vault.state
    assert VaultState.from_json(state.to_json()).kept == state.kept
    assert VaultState.from_json(state.to_json()).keep_runs == state.keep_runs


# ---------------------------------------------------------------- what goes up


def test_new_changed_renamed_and_deleted_files(
    lab: Lab, share: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("burrow.jobs.remove.MOST_UNUSED", "0")
    letter, other = rf"{share}\letters\a.bin", rf"{share}\b.bin"
    before = _snapshot(share)
    _keep(lab, share)
    assert eventually(lambda: _is_done(lab), 60)
    assert lab.is_safe(letter)
    assert lab.is_safe(other)
    assert _snapshot(share) == before
    assert lab.vault.worker.result is None  # Nobody asked, so there is no notice.
    assert _health(lab)["state"] == "good"
    (folder,) = lab.api.get_keeping()["folders"]
    assert folder["checked"]
    assert (folder["problem"], folder["waiting"]) == ("", 0)

    _write_old(letter, 3 * MB)
    _age(letter, 500)
    renamed = rf"{share}\c.bin"
    os.rename(other, renamed)
    new = _write_old(rf"{share}\new.bin", MB)
    sent = lab.cloud_size()
    after = _snapshot(share)
    _run_again(lab)
    assert all(map(lab.is_safe, (letter, renamed, new)))
    assert lab.restored_digest(letter) == digest(letter)
    assert to_vault(other) in lab.vault.catalog.latest  # The old name stays in Drive.
    assert lab.cloud_size() < sent + 4.5 * MB  # The renamed file was not sent again.
    assert _snapshot(share) == after
    assert not lab.questions("new")

    os.remove(new)
    _run_again(lab)
    assert to_vault(new) in lab.vault.catalog.latest
    assert lab.check_everything() == "done"


@pytest.mark.parametrize(("position", "state"), [(MB, "changed"), (290 * MB, "both")])
def test_file_that_changes_during_the_upload_goes_up_again(
    lab: Lab, share: str, position: int, state: str
) -> None:
    """In front of the place restic has reached, or behind it: then the change is in Drive."""
    big = _keep_a_big_file(lab, share)
    with open(big, "r+b") as file:
        file.seek(position)
        file.write(os.urandom(MB))
    assert eventually(lambda: _is_done(lab), 90)
    assert eventually(lambda: lab.state(big) == state)
    assert (lab.restored_digest(big) == digest(big)) == (state == "both")
    _age(big, 200)
    _run_again(lab)
    assert lab.is_safe(big)
    assert lab.restored_digest(big) == digest(big)


def test_file_that_was_just_saved_waits(lab: Lab, share: str) -> None:
    fresh = write(rf"{share}\fresh.bin", KB)
    _keep(lab, share)
    assert eventually(lambda: _is_done(lab), 60)
    assert to_vault(fresh) not in lab.vault.catalog.latest
    assert lab.api.get_state()["keeping"]["waiting"] == 1
    assert not lab.questions("new")  # It goes up without a question, but later.
    _age(fresh, 1000)
    _run_again(lab)
    assert lab.is_safe(fresh)


def test_file_that_was_deleted_from_drive_does_not_come_back(lab: Lab, share: str) -> None:
    _keep(lab, share)
    assert eventually(lambda: _is_done(lab), 60)
    file = to_vault(rf"{share}\b.bin")
    lab.after(lambda: lab.api.remove_from_cloud([file], "", "DELETE", False))
    assert file not in lab.vault.catalog.latest
    _run_again(lab)
    assert file not in lab.vault.catalog.latest


# ---------------------------------------------------------------- when something is in the way


@pytest.fixture
def is_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog, "is_network_drive", lambda _: True)


@pytest.mark.usefixtures("is_network")
def test_unreachable_folder_is_not_an_empty_one(lab: Lab, share: str) -> None:
    _keep(lab, share)
    assert eventually(lambda: _is_done(lab), 60)
    known = dict(lab.vault.catalog.latest)
    os.rename(share, f"{share}-gone")
    lab.app.keeping.change(closed_window=0)
    lab.app.keeping._next_try = 0
    assert eventually(lambda: _health(lab)["state"] == "problem", 60)
    lab.wait()
    (folder,) = lab.api.get_keeping()["folders"]
    assert folder["problem"] == KeepProblem.UNREACHABLE
    assert lab.vault.catalog.latest == known
    assert lab.state(rf"{share}\b.bin") == "unknown"
    assert not lab.questions("new")
    assert not _is_done(lab)  # Tried again in the same night.

    os.rename(f"{share}-gone", share)
    lab.app.keeping._next_try = 0
    assert eventually(lambda: _is_done(lab), 60)
    assert _health(lab)["state"] == "good"


@pytest.mark.usefixtures("is_network")
def test_folder_that_goes_away_midway(lab: Lab, share: str) -> None:
    with _at_start_of_upload(lambda: os.rename(share, f"{share}-gone")):
        _keep(lab, share)
        assert eventually(lambda: lab.vault.state.keep_failure is not None, 60)
    lab.wait()
    (folder,) = lab.api.get_keeping()["folders"]
    assert folder["problem"] == KeepProblem.UNREACHABLE
    assert not lab.vault.catalog.latest
    os.rename(f"{share}-gone", share)
    lab.app.keeping._next_try = 0
    assert eventually(lambda: _is_done(lab), 60)
    assert lab.is_safe(rf"{share}\b.bin")


def test_restart_midway(lab: Lab, share: str) -> None:
    big = _keep_a_big_file(lab, share)
    lab.app.lock()  # Possible at any time, because nothing is lost.
    assert digest(big)  # Nothing holds the file any more.
    lab.app.keeping._next_try = 0
    lab.app.unlock(PASSWORD)
    assert not lab.vault.state.unfinished  # Or it would go on by day and without the limit.
    assert eventually(lambda: _is_done(lab), 90)
    assert lab.is_safe(big)
    assert lab.check_everything() == "done"


def test_drive_without_room(lab: Lab, share: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lab.storage, "free_bytes", lambda: MB)
    _keep(lab, share)
    assert eventually(lambda: lab.vault.state.keep_failure is not None, 60)
    lab.wait()
    assert "too little room" in _health(lab)["lines"][1]["text"]
    assert not lab.vault.catalog.latest
    monkeypatch.undo()
    lab.app.keeping._next_try = 0
    assert eventually(lambda: _is_done(lab), 60)
    assert lab.is_safe(rf"{share}\b.bin")


# ---------------------------------------------------------------- the night and the user


def test_locked_vault_makes_up_for_it(lab: Lab, share: str) -> None:
    _keep(lab, share, **DAY)
    time.sleep(2)
    assert not lab.vault.worker.is_busy  # By day, nothing starts by itself.
    lab.app.lock()
    assert not lab.api.get_state()["kept_folders_wait"]
    lab.app.keeping.change(used_window=0)  # A night has passed.
    assert lab.api.get_state()["kept_folders_wait"]
    lab.app.unlock(PASSWORD)
    assert eventually(lambda: _is_done(lab), 60)
    assert lab.is_safe(rf"{share}\b.bin")
    lab.app.lock()
    assert not lab.api.get_state()["kept_folders_wait"]


@pytest.mark.parametrize(("obstacle", "health"), [("", "good"), ("limit", "problem")])
def test_end_of_the_night(
    lab: Lab, share: str, obstacle: str, health: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = _keep_a_big_file(lab, share)
    monkeypatch.setattr(Engine, "obstacle", obstacle)
    lab.app.keeping.change(**DAY)
    job = lab.vault.worker.current
    assert isinstance(job, KeepFolders)
    object.__setattr__(job, "until", time.time())
    assert eventually(lambda: not lab.vault.worker.is_busy, 30)
    assert _health(lab)["state"] == health  # Being out of time alone is no failure.
    assert lab.state(big) == "local"
    assert lab.api.get_state()["keeping"]["waiting"] == 3
    assert not lab.vault.state.cleanup_pending


def test_user_comes_first(lab: Lab, share: str) -> None:
    mine = write(lab.path("mine", "file.bin"), MB)
    big = _keep_a_big_file(lab, share)
    lab.call(lab.api._check_chosen([lab.path("mine")]))
    assert eventually(lambda: lab.is_safe(mine), 60)
    assert lab.state(big) == "local"  # It did not have to wait for the big one.
    lab.app.keeping._next_try = 0
    assert eventually(lambda: _is_done(lab), 90)
    assert lab.is_safe(big)


def test_cancel_and_pause(lab: Lab, share: str) -> None:
    _keep_a_big_file(lab, share)
    lab.api.cancel()
    assert eventually(lambda: _is_done(lab))  # Not again in this night.
    assert not lab.vault.state.cleanup_pending

    lab.api.change_keeping({"is_paused": True, "used_window": 5})
    assert lab.app.keeping.schedule.used_window != 5
    assert _health(lab)["state"] == "warning"
    lab.app.keeping.change(closed_window=0)
    time.sleep(2)
    assert not lab.vault.worker.is_busy


def test_folder_that_is_added_during_the_backup(lab: Lab, share: str) -> None:
    second = _write_old(lab.path("second", "file.bin"), MB)
    with _at_start_of_upload(lambda: lab.api._keep([lab.path("second")])):
        _keep(lab, share)
        assert eventually(lambda: lab.is_safe(rf"{share}\b.bin"), 60)
    lab.wait()
    assert not _is_done(lab)
    lab.app.keeping._next_try = 0
    assert eventually(lambda: _is_done(lab), 60)
    assert lab.is_safe(second)


def test_unexpected_error_is_not_tried_again_at_once(
    lab: Lab, share: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tries = []

    def fail(_: object) -> None:
        tries.append(1)
        raise RuntimeError("unexpected")

    monkeypatch.setattr(keep._Keeper, "run", fail)
    _keep(lab, share, **DAY)
    lab.api.check_kept_folders()
    assert eventually(lambda: tries)
    time.sleep(3)
    assert len(tries) == 1


def test_backup_on_request(lab: Lab, share: str) -> None:
    _keep(lab, share, **DAY)
    lab.vault.worker.result = None
    lab.call(lab.api.check_kept_folders())
    assert eventually(lambda: lab.vault.worker.result is not None, 60)
    assert "uploaded" in lab.report
    assert lab.is_safe(rf"{share}\b.bin")
    lab.vault.worker.result = None
    lab.call(lab.api.check_kept_folders())
    assert eventually(lambda: lab.vault.worker.result is not None, 60)
    assert "Nothing is new" in lab.report


def test_own_speed_limit(lab: Lab, share: str) -> None:
    """A folder in place of Drive ignores the limit, so only the order to rclone is checked."""
    limits = []
    with _at_start_of_upload(lambda: limits.append(lab.vault.engine._bandwidth_limit())):
        _keep(lab, share, limit=2.0)
        assert eventually(lambda: _is_done(lab), 60)
    assert limits == ["1953K:off"]
    assert lab.vault.engine._bandwidth_limit() == "off"


def test_vault_stays_open_only_if_wanted(lab: Lab, share: str) -> None:
    _keep(lab, share, **DAY)
    hold = lab.app.keeping.holds_vault_open
    assert not hold(time.time())
    lab.app.keeping.change(stays_unlocked=True)
    assert hold(time.time())  # Used after the last night, so it waits for the next one.
    assert not hold(time.time() - 3 * _HOUR)
    lab.app.keeping.change(**NIGHT)
    assert hold(0)
    lab.app.keeping.change(closed_window=lab.app.keeping.schedule.last_start(time.time()))
    assert not hold(time.time())


def test_folder_is_no_longer_kept(lab: Lab, share: str) -> None:
    _keep(lab, share)
    assert eventually(lambda: _is_done(lab), 60)
    lab.call(lab.api.stop_keeping(share))
    assert lab.api.get_state()["keeping"] is None
    assert eventually(lambda: not lab.app.keeping.schedule.is_on)
    assert lab.is_safe(rf"{share}\b.bin")
    with pytest.raises(BurrowError, match="drive letter"):
        lab.api._keep(["\\\\server\\share"])
    assert keeping.Keeping.folders(lab.vault) == []


# ---------------------------------------------------------------- unusually many changes


def _many_files(lab: Lab, share: str) -> list[str]:
    files = [_write_old(rf"{share}\notes\{number}.txt", 10 * KB) for number in range(40)]
    _keep(lab, share)
    assert eventually(lambda: _is_done(lab), 60)
    lab.wait()
    return files


def test_many_changes_wait_for_an_answer(lab: Lab, share: str) -> None:
    files = _many_files(lab, share)
    for file in files[:24]:  # A busy day.
        _write_old(file, 11 * KB)
    _run_again(lab)
    assert all(map(lab.is_safe, files))

    for file in files[:26]:
        _write_old(file, 12 * KB)
    new = _write_old(rf"{share}\new.txt", KB)
    _run_again(lab)  # Asking once is enough for this night.
    assert lab.state(files[0]) == "changed"
    assert lab.state(new) == "local"
    (folder,) = lab.api.get_keeping()["folders"]
    assert folder["problem"] == KeepProblem.MANY_CHANGES
    assert _health(lab)["state"] == "problem"
    (question,) = lab.questions()
    assert (question["kind"], question["count"], question["total"]) == ("many-changes", 26, 42)

    lab.call(lab.api.answer_many_changes(share, False))
    assert not lab.questions()
    _run_again(lab)
    assert lab.questions()  # Another night, another question.
    lab.vault.worker.result = None
    lab.call(lab.api.answer_many_changes(share, True))
    assert not lab.questions()
    assert eventually(lambda: lab.vault.worker.result is not None, 60)
    lab.wait()
    assert all(map(lab.is_safe, (*files, new)))
    assert _health(lab)["state"] == "good"
    assert not lab.vault.state.kept[share].changes_accepted
    assert len(lab.vault.catalog.versions.of(to_vault(files[0]))) == 2


def test_other_times_are_not_many_changes(lab: Lab, share: str) -> None:
    """A copy program that does not keep the times touches every file."""
    files = _many_files(lab, share)
    for file in files:
        os.utime(file, (1.6e9, 1.6e9))
    snapshots = set(lab.vault.catalog.snapshots)
    lab.app.keeping.change(closed_window=0, used_window=0)
    lab.app.keeping._next_try = 0
    assert eventually(lambda: lab.vault.notes.compared_times, 60)
    lab.wait()
    assert not lab.questions()
    lab.app.keeping._next_try = 0
    assert eventually(lambda: _is_done(lab), 60)
    assert _health(lab)["state"] == "good"
    assert set(lab.vault.catalog.snapshots) == snapshots
