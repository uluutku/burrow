"""What could make room on a disk, and that nothing leaves without its proof."""

import os
from pathlib import Path

import pytest

from burrow import room
from burrow.file_tree import FileState
from burrow.jobs import shrink
from burrow.paths import to_vault
from burrow.room import DiskContent, RoomKind, RoomSearch

from .clips import codec_of, make_clip
from .lab import MB, Lab, eventually, write


@pytest.fixture(autouse=True)
def small_things_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(room, "_SMALLEST_FOLDER", 2 * MB)
    monkeypatch.setattr(room, "_SMALLEST_VIDEO", 1 * MB)
    monkeypatch.setattr(room, "_SMALLEST_ITEM", 1)


def _look(root: Path, states: dict[str, FileState] | None = None) -> DiskContent:
    by_name = states or {}
    disk = DiskContent(str(root), lambda file: by_name.get(os.path.basename(file)))
    for _ in disk.walk():
        pass
    return disk


def _large(disk: DiskContent) -> dict[str, int]:
    return {os.path.basename(folder): size // MB for folder, size in disk.large_folders()}


def test_folders_are_offered_as_a_whole(tmp_path: Path) -> None:
    write(str(tmp_path / "trip" / "one" / "a.bin"), 2 * MB)
    write(str(tmp_path / "trip" / "two" / "b.bin"), 1 * MB)
    write(str(tmp_path / "small" / "c.bin"), MB)
    # Hardly anything of its own: the two folders in it can be chosen one by one.
    write(str(tmp_path / "all" / "first" / "d.bin"), 3 * MB)
    write(str(tmp_path / "all" / "second" / "e.bin"), 4 * MB)
    disk = _look(tmp_path)
    assert _large(disk) == {"trip": 3, "first": 3, "second": 4}
    assert len(list(disk.files_below(str(tmp_path / "trip")))) == 2


def test_programs_stay(tmp_path: Path) -> None:
    write(str(tmp_path / "game" / "engine.dll"), 1000)
    write(str(tmp_path / "game" / "data" / "a.bin"), 3 * MB)
    write(str(tmp_path / "project" / ".git" / "pack"), 3 * MB)
    write(str(tmp_path / "project" / "b.bin"), 3 * MB)
    write(str(tmp_path / "Windows" / "c.bin"), 3 * MB)
    write(str(tmp_path / "mixed" / "tool" / "tool.dll"), 1000)
    write(str(tmp_path / "mixed" / "films" / "d.bin"), 3 * MB)
    assert _large(_look(tmp_path)) == {"films": 3}


def test_what_is_in_drive_does_not_count_and_changes_stay(tmp_path: Path) -> None:
    write(str(tmp_path / "saved" / "saved.bin"), 3 * MB)
    write(str(tmp_path / "edited" / "edited.bin"), 100)
    write(str(tmp_path / "edited" / "new.bin"), 3 * MB)
    states = {"saved.bin": FileState.BOTH, "edited.bin": FileState.CHANGED}
    assert _large(_look(tmp_path, states)) == {}


def test_from_the_list_to_a_free_disk(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shrink, "temporary_folder", lab.temporary_folder)
    monkeypatch.setattr(room, "find_program_files", lambda *_: iter(()))
    monkeypatch.setattr(RoomSearch, "_look_through_disk", lambda _: _look(Path(lab.path("things"))))
    # The rest of the disk is not the business of a test.
    saved = write(lab.path("saved", "a.bin"), 3 * MB)
    assert lab.upload(lab.path("saved")) == "done"
    lab.refresh()
    new = write(lab.path("things", "new", "b.bin"), 3 * MB)
    film = make_clip(lab.path("things", "films", "film.mp4"))
    lab.call(lab.api.look_for_room(new[0].upper()))
    assert eventually(lambda: lab.api.get_room()["is_done"])
    items = lab.api.get_room()["items"]
    assert [item["kind"] for item in items] == [*RoomKind][:3]
    assert [os.path.basename(item["folder"]) for item in items] == ["saved", "films", "new"]
    assert os.path.exists(saved)

    ids = [item["id"] for item in items]
    assert lab.call(lab.api.count_oversized_in_room(ids)) == {"count": 0, "size": 0}
    lab.after(lambda: lab.api.make_room(ids, False))
    assert not os.path.exists(saved)
    assert not os.path.exists(new)
    assert codec_of(film) == "av1"
    assert {to_vault(saved), to_vault(new)} <= lab.vault.catalog.latest.keys()
    assert lab.check_everything() == "done"


def test_file_that_came_later_stays(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    """The user agreed to what the list showed, not to more."""
    monkeypatch.setattr(room, "find_program_files", lambda *_: iter(()))
    monkeypatch.setattr(RoomSearch, "_look_through_disk", lambda _: _look(Path(lab.path("things"))))
    old = write(lab.path("things", "old", "a.bin"), 3 * MB)
    lab.call(lab.api.look_for_room(old[0].upper()))
    assert eventually(lambda: lab.api.get_room()["is_done"])
    late = write(lab.path("things", "old", "late.bin"), MB)
    lab.after(lambda: lab.api.make_room([i["id"] for i in lab.api.get_room()["items"]], False))
    assert not os.path.exists(old)
    assert os.path.exists(late)
