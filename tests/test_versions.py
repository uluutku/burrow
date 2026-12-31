"""What a backup that runs by itself replaces stays for 30 days, whatever happens meanwhile."""

import os
import shutil
import time
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from burrow import versions
from burrow.catalog import Entry, Snapshot
from burrow.jobs.restore import RestoreVersion
from burrow.jobs.upload import Uploader
from burrow.paths import to_vault
from burrow.vault.extras import Kind
from burrow.vault.state import VaultKeys, VaultState
from burrow.versions import EarlierVersions

from .lab import KB, MB, Lab, digest, eventually, write

DAY = 24 * 3600


class Clock:
    """Only for the versions; everything else lives in the present."""

    def __init__(self) -> None:
        self.ahead = 0.0

    def time(self) -> float:
        return time.time() + self.ahead


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    patched = SimpleNamespace(time=clock.time, strftime=time.strftime, localtime=time.localtime)
    monkeypatch.setattr(versions, "time", patched)
    return clock


@pytest.fixture
def folder(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setattr("burrow.jobs.remove.MOST_UNUSED", "0")
    folder = lab.path("documents")
    _write_old(rf"{folder}\letter.bin", 2 * MB)
    _write_old(rf"{folder}\steady.bin", MB)
    lab.app.keeping.keep(lab.vault, [folder])
    _back_up(lab)
    yield folder


def _write_old(path: str, content: int | bytes, age: float = 1000) -> str:
    write(path, content)
    then = time.time() - age
    os.utime(path, (then, then))
    return path


def _back_up(lab: Lab) -> None:
    """What happens in a night, and what follows from it."""
    lab.vault.worker.result = None
    lab.api.check_kept_folders()
    assert eventually(lambda: lab.vault.worker.result is not None, 60)
    lab.wait()


def _pass_days(lab: Lab, clock: Clock, days: int) -> None:
    """The vault is used every day."""
    for _ in range(days // 5):
        clock.ahead += 5 * DAY
        lab.vault.catalog.versions.note_time()


def _versions(lab: Lab, file: str) -> list[dict]:
    return lab.call(lab.api.get_versions(to_vault(file)))["versions"]


# ---------------------------------------------------------------- in a vault


def test_replaced_version_stays_and_goes(lab: Lab, folder: str, clock: Clock) -> None:
    letter = rf"{folder}\letter.bin"
    first, size = digest(letter), lab.cloud_size()
    _write_old(letter, 3 * MB, 900)
    _back_up(lab)
    assert lab.is_safe(letter)
    (version,) = _versions(lab, letter)
    assert (version["size"], version["is_original"]) == (2 * MB, False)
    assert version["until"][:10] == time.strftime(
        "%Y-%m-%d", time.localtime(time.time() + 30 * DAY)
    )
    assert not lab.questions()
    listed = lab.api.list_folder(f"{to_vault(folder)}/", "", "")
    assert listed["earlier_bytes"] == 2 * MB
    assert listed["totals"]["in_cloud"]["size"] == 4 * MB
    assert [file["earlier"] for file in listed["files"]] == [1, 0]
    assert lab.cloud_size() > size + 2 * MB

    now = digest(letter)
    lab.after(lambda: lab.api.restore_version(to_vault(letter), version["snapshot"], False))
    (copy,) = [name for name in os.listdir(folder) if "(" in name]
    assert digest(rf"{folder}\{copy}") == first
    assert digest(letter) == now
    os.remove(rf"{folder}\{copy}")

    _pass_days(lab, clock, 25)
    lab.refresh()
    assert len(_versions(lab, letter)) == 1
    _pass_days(lab, clock, 5)
    lab.refresh()
    assert not _versions(lab, letter)
    assert lab.cloud_size() < size + 2 * MB
    assert lab.restored_digest(letter) == now
    assert lab.is_safe(rf"{folder}\steady.bin")
    assert lab.check_everything() == "done"


def test_several_changes_go_in_their_order(lab: Lab, folder: str, clock: Clock) -> None:
    letter, digests = rf"{folder}\letter.bin", []
    for number in range(1, 4):
        digests.insert(0, digest(letter))
        _write_old(letter, 2 * MB + number * KB, 900 - number * 100)
        _back_up(lab)
        _pass_days(lab, clock, 10)
    # By hand the older version would go at once. With one before it that has to stay, it waits.
    digests.insert(0, digest(letter))
    _write_old(letter, 3 * MB, 500)
    lab.refresh()
    lab.after(lambda: lab.api.upload([to_vault(letter)], ""))
    assert lab.is_safe(letter)
    assert len(_versions(lab, letter)) >= 3

    for version, expected in zip(_versions(lab, letter), digests, strict=False):
        target = lab.path("back", version["snapshot"])
        assert lab.run(RestoreVersion(to_vault(letter), version["snapshot"], target)) == "done"
        assert digest(os.path.join(target, os.listdir(target)[0])) == expected
    for _ in range(4):
        _pass_days(lab, clock, 10)
        lab.refresh()
    assert not _versions(lab, letter)
    assert lab.restored_digest(letter) == digest(letter)


def test_list_that_is_built_anew_from_drive(lab: Lab, folder: str) -> None:
    letter = rf"{folder}\letter.bin"
    _write_old(letter, 3 * MB, 900)
    _back_up(lab)
    # A record is rewritten when a neighbour is deleted, and has to keep what it says.
    neighbour = [to_vault(rf"{folder}\steady.bin")]
    lab.after(lambda: lab.api.remove_from_cloud(neighbour, "", "DELETE", False))
    before = _versions(lab, letter)
    assert len(before) == 1

    lab.app.lock()
    shutil.rmtree(os.path.join(lab.profile, "extras"))
    lab.app.unlock("a password for tests")
    lab.wait()
    assert lab.vault.extras.names(Kind.NAMES)
    assert _versions(lab, letter) == before
    assert lab.is_safe(letter)

    # The same on a computer that knows nothing about the time that has passed.
    state = lab.vault.state
    state.replaced_at, state.time_seen, state.time_noted = {}, 0, 0
    lab.restart()
    assert len(_versions(lab, letter)) == 1


def test_version_stays_while_the_new_one_is_not_verified(
    lab: Lab, folder: str, clock: Clock
) -> None:
    letter = rf"{folder}\letter.bin"
    _write_old(letter, 3 * MB, 900)
    _back_up(lab)
    lab.vault.state.damaged_files = frozenset({to_vault(letter)})
    _pass_days(lab, clock, 60)
    lab.refresh()
    assert len(_versions(lab, letter)) == 1
    lab.vault.state.damaged_files = frozenset()
    lab.refresh()
    assert not _versions(lab, letter)


def test_restart_while_versions_are_deleted(lab: Lab, folder: str, clock: Clock) -> None:
    letter = rf"{folder}\letter.bin"
    _write_old(letter, 3 * MB, 900)
    _back_up(lab)
    _pass_days(lab, clock, 30)
    with lab.at_step("Deleting pieces in Drive", lab.vault.worker.interrupt):
        lab.refresh()
    lab.restart()
    assert not _versions(lab, letter)
    assert lab.is_safe(letter)
    assert lab.restored_digest(letter) == digest(letter)
    assert lab.check_everything() == "done"


def test_clock_that_was_ahead_during_an_upload(
    lab: Lab, folder: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    letter = rf"{folder}\letter.bin"
    _write_old(letter, 3 * MB, 900)
    with monkeypatch.context() as wrong:
        wrong.setattr(Uploader, "_time_arguments", lambda _: ("--time", "2031-05-01 12:00:00"))
        _back_up(lab)
    _write_old(letter, 4 * MB, 800)
    _back_up(lab)
    assert lab.is_safe(letter)
    assert lab.restored_digest(letter) == digest(letter)
    assert [version["size"] for version in _versions(lab, letter)] == [3 * MB, 2 * MB]


def test_moved_file_keeps_its_versions(lab: Lab, folder: str) -> None:
    letter = rf"{folder}\letter.bin"
    first = digest(letter)
    _write_old(letter, 3 * MB, 900)
    _back_up(lab)
    os.rename(letter, rf"{folder}\renamed.bin")
    _back_up(lab)
    lab.refresh()
    assert not lab.questions()
    assert lab.is_safe(rf"{folder}\renamed.bin")
    (version,) = _versions(lab, letter)
    target = lab.path("back")
    assert lab.run(RestoreVersion(to_vault(letter), version["snapshot"], target)) == "done"
    assert digest(os.path.join(target, os.listdir(target)[0])) == first


# ---------------------------------------------------------------- only the clock


PATH = "/D/a.txt"


def _state() -> VaultState:
    return VaultState(VaultKeys("", "", ""), {})


def _earlier(state: VaultState, replaced: float) -> EarlierVersions:
    earlier = EarlierVersions(state)
    old = Snapshot("2026-01-01T03:00:00", "one", {PATH: Entry(1, "2026-01-01T00:00:00", "one")})
    text = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(replaced))
    new = Snapshot(text, "two", {PATH: Entry(2, text, "two")}, keeps_replaced=True)
    earlier.use({"one": old, "two": new})
    earlier.note_time()
    return earlier


def _goes(earlier: EarlierVersions) -> bool:
    earlier.note_time()
    return bool(list(earlier.that_may_go(PATH)))


def test_clock_that_jumps(clock: Clock) -> None:
    earlier = _earlier(_state(), time.time())
    clock.ahead = 5000 * DAY
    assert not _goes(earlier)
    clock.ahead = -5000 * DAY
    assert not _goes(earlier)
    clock.ahead = 0
    for _ in range(20):  # An empty battery on the board: wrong at every start.
        clock.ahead = -9000 * DAY
        assert not _goes(earlier)
        clock.ahead = 0
        assert not _goes(earlier)


def test_vault_that_was_locked_for_weeks(clock: Clock) -> None:
    earlier = _earlier(_state(), time.time())
    clock.ahead = 60 * DAY
    assert not _goes(earlier)  # The user has not had a chance to notice anything yet.
    for _ in range(28):
        clock.ahead += DAY
        assert not _goes(earlier)
    clock.ahead += 2 * DAY
    assert _goes(earlier)


def test_version_replaced_by_a_clock_that_was_ahead(clock: Clock) -> None:
    earlier = _earlier(_state(), time.time() + 3000 * DAY)
    for _ in range(29):
        clock.ahead += DAY
        assert not _goes(earlier)
    clock.ahead += 2 * DAY
    assert _goes(earlier)


def test_state_of_an_older_vault() -> None:
    data = _state().to_json()
    for name in ("smaller", "originals_in_drive", "time_seen", "time_noted", "replaced_at"):
        del data[name]
    data["kept"] = {r"D:\a": {"checked": "2026-12-31T03:10:00", "problem": ""}}
    state = VaultState.from_json(data)
    assert (state.smaller, state.replaced_at, state.time_seen) == ({}, {}, 0)
    assert not state.kept[r"D:\a"].changes_accepted
    earlier = EarlierVersions(state)
    names = ("one", "two")
    earlier.use({n: Snapshot("2026-01-01T03:00:00", n, {PATH: Entry(1, n, n)}) for n in names})
    assert _goes(earlier)  # Replaced by hand, so the old rule holds.
