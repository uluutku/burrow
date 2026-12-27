"""Files that moved: the record follows, and nothing is uploaded again."""

import os
import shutil
import threading
import time
from collections.abc import Callable, Iterable, Mapping

import pytest

from burrow import finder
from burrow.changes import Changes
from burrow.jobs import moves
from burrow.jobs.moves import SearchFolder
from burrow.jobs.refresh import Refresh
from burrow.messages import BurrowError
from burrow.paths import to_vault

from .lab import KB, MB, Lab, alter, digest, eventually, write


@pytest.fixture
def bench(lab: Lab) -> str:
    """An uploaded folder."""
    folder = lab.path("Desktop", "bench")
    write(rf"{folder}\film [1].bin", 20 * MB)
    write(rf"{folder}\sub\b.bin", 3 * MB)
    write(rf"{folder}\sub\note.txt", b"hello")
    write(rf"{folder}\empty.txt", b"")
    assert lab.upload(folder) == "done"
    return folder


def _upload_and_move(lab: Lab, name: str, size: int) -> tuple[str, str]:
    """A file that is found in its new place; the question is still open."""
    old, new = lab.path(name, "k.bin"), os.path.join(lab.other_disk, name, "k.bin")
    write(old, size)
    assert lab.upload(lab.path(name)) == "done"
    os.makedirs(os.path.dirname(new))
    shutil.move(old, new)
    lab.refresh()
    assert len(lab.questions("moved")) == 1
    return old, new


def test_folder_on_another_disk(lab: Lab, bench: str) -> None:
    film = digest(rf"{bench}\film [1].bin")
    size = lab.cloud_size()
    new = os.path.join(lab.other_disk, "bench")
    shutil.move(bench, new)
    lab.refresh()
    (question,) = lab.questions()
    assert (question["old_folder"], question["new_folder"]) == (bench, new)
    assert question["count"] == 4
    assert lab.state(rf"{bench}\film [1].bin") == "cloud"  # Nothing changes before the answer.

    assert lab.accept_moves() == "done"
    names = (r"film [1].bin", r"sub\b.bin", r"sub\note.txt", "empty.txt")
    assert lab.files_in_vault() == {os.path.join(new, name) for name in names}
    assert all(map(lab.is_safe, lab.files_in_vault()))
    assert lab.cloud_size() < size + 100 * KB
    assert lab.vault.state.sources == (new,)
    assert not lab.questions()
    assert lab.check_everything() == "done"
    assert lab.restored_digest(rf"{new}\film [1].bin") == film


def test_renamed_files_are_found_by_their_number(
    lab: Lab, bench: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(finder, "walk", lambda *_: iter(()))  # Without any search.
    renamed = os.path.join(os.path.dirname(bench), "another name")
    os.rename(bench, renamed)
    os.rename(rf"{renamed}\film [1].bin", rf"{renamed}\new name.bin")
    lab.refresh()
    assert sum(question["count"] for question in lab.questions("moved")) == 4
    assert lab.accept_moves() == "done"
    assert len(lab.files_in_vault()) == 4
    assert all(file.startswith(renamed) for file in lab.files_in_vault())


def test_only_a_part_moved_and_one_file_was_altered(lab: Lab, bench: str) -> None:
    film = digest(rf"{bench}\film [1].bin")
    new = os.path.join(lab.other_disk, "bench")
    os.makedirs(rf"{new}\sub")
    shutil.move(rf"{bench}\sub\b.bin", rf"{new}\sub\b.bin")
    shutil.move(rf"{bench}\film [1].bin", rf"{new}\film [1].bin")
    alter(rf"{new}\film [1].bin", 0, b"X" * 100)
    shutil.copy2(rf"{bench}\sub\note.txt", rf"{new}\sub\note.txt")  # A copy is no move.
    size = lab.cloud_size()
    lab.refresh()
    assert sum(question["count"] for question in lab.questions("moved")) == 2
    assert lab.accept_moves() == "problem"
    assert lab.is_safe(rf"{new}\sub\b.bin")
    assert rf"{bench}\sub\b.bin" not in lab.files_in_vault()
    assert rf"{bench}\film [1].bin" in lab.files_in_vault()
    assert rf"{new}\film [1].bin" not in lab.files_in_vault()
    assert lab.cloud_size() < size + 100 * KB
    assert lab.restored_digest(rf"{bench}\film [1].bin") == film
    lab.refresh()
    assert not lab.questions("moved")


@pytest.mark.parametrize(
    ("altered_bytes", "size"), [(120 * MB, 180 * MB), (MB, 80 * MB)], ids=["much", "little"]
)
def test_other_content_that_the_quick_look_missed(
    lab: Lab, monkeypatch: pytest.MonkeyPatch, altered_bytes: int, size: int
) -> None:
    old, new = _upload_and_move(lab, "altered", size)
    before = digest(new)
    alter(new, 30 * MB, os.urandom(altered_bytes))
    monkeypatch.setattr(moves, "has_same_content", lambda *_, **__: True)
    cloud = lab.cloud_size()
    assert lab.accept_moves() == "problem"
    monkeypatch.undo()
    assert lab.cloud_size() < cloud + MB
    assert lab.files_in_vault() == {old}
    assert not lab.vault.state.unfinished
    assert not lab.vault.state.cleanup_pending
    assert lab.restored_digest(old) == before


def test_cancelled_move_can_be_done_later(lab: Lab) -> None:
    old, new = _upload_and_move(lab, "later", 200 * MB)
    with lab.at_step("Comparing the files in the new place", lab.api.cancel):
        assert lab.accept_moves() == "done"
    assert lab.files_in_vault() == {old}
    assert not lab.vault.state.cleanup_pending
    lab.vault.changes.search_again([to_vault(old)])
    lab.refresh()
    assert lab.accept_moves() == "done"
    assert lab.files_in_vault() == {new}


def test_stopped_before_the_old_record_goes(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    old, new = _upload_and_move(lab, "stopped", 5 * MB)

    def fail(*_: object) -> None:
        raise BurrowError("stopped by the test")

    monkeypatch.setattr(moves, "remove_records", fail)
    assert lab.accept_moves() == "problem"
    monkeypatch.undo()
    assert lab.files_in_vault() == {old, new}
    lab.restart()
    (question,) = lab.questions("moved")
    assert question["is_recorded_twice"]
    assert lab.accept_moves() == "done"
    assert lab.files_in_vault() == {new}


def test_folder_shown_by_the_user(lab: Lab) -> None:
    old = write(lab.path("shown", "n.bin"), 3 * MB)
    assert lab.upload(lab.path("shown")) == "done"
    new = os.path.join(lab.other_disk, "by hand", "inner", "n.bin")
    os.makedirs(os.path.dirname(new))
    shutil.move(old, new)
    os.utime(new, (1e9, 1e9))
    lab.refresh()
    assert not lab.questions("moved")  # Another time and another folder name: only a guess.
    lab.run(SearchFolder((to_vault(old),), os.path.join(lab.other_disk, "by hand")))
    assert lab.accept_moves() == "done"
    assert lab.files_in_vault() == {new}
    assert lab.is_safe(new)


def test_file_that_was_away_for_a_while(lab: Lab, bench: str) -> None:
    """Not found once must not mean that a later move is missed."""
    file, new = rf"{bench}\sub\b.bin", os.path.join(lab.other_disk, "bench", "b.bin")
    os.remove(file)
    lab.refresh()
    assert lab.after(lambda: lab.api.restore([to_vault(file)], "", False)) == "done"
    os.makedirs(os.path.dirname(new))
    shutil.move(file, new)
    lab.refresh()
    assert lab.accept_moves() == "done"
    assert lab.is_safe(new)


def test_uploading_a_folder_that_only_moved(lab: Lab, bench: str) -> None:
    new = os.path.join(lab.other_disk, "bench")
    shutil.move(bench, new)
    extra = write(rf"{new}\extra.txt", b"new")
    lab.vault.catalog.scan_disks(lambda *_, **__: None, lambda _: None)
    answer = lab.call(lab.api._check_chosen([new]))
    assert answer["moved"] == 4
    assert answer["old_folder"] == bench
    assert lab.after(lambda: lab.api.confirm_upload(True)) == "done"
    assert len(lab.files_in_vault()) == 5
    assert all(file.startswith(new) for file in lab.files_in_vault())
    assert lab.is_safe(extra)


# ---------------------------------------------------------------- moving once more meanwhile

_STEPS = {
    "quick look": ("Taking a quick look", 1),
    "counting": ("Counting the files", 1),
    "comparing": ("Comparing the files in the new place", 1),
    "sample": ("Opening a small sample", 1),
    "second sample": ("Opening a small sample", 2),
    "hashes": ("Comparing the hashes", 1),
    "new records": ("Comparing the new records", 1),
    "old records": ("Taking the records of the old place", 1),
    "pieces": ("Deleting pieces", 1),
}


@pytest.fixture
def small(lab: Lab) -> tuple[str, str, Callable[[str], bool]]:
    """An uploaded folder with a film and other files, its new place, and a complete check."""
    old, new = lab.path("Desktop", "small"), os.path.join(lab.other_disk, "small")
    names = ("film.mp4", "a.bin", r"sub\b.txt")
    for name in names:
        write(os.path.join(old, name), 2 * MB)
    assert lab.upload(old) == "done"

    def is_all_in(folder: str) -> bool:
        files = {os.path.join(folder, name) for name in names}
        return (
            lab.files_in_vault() == files
            and all(map(lab.is_safe, files))
            and not lab.questions()
            and not lab.vault.state.unfinished
        )

    return old, new, is_all_in


@pytest.mark.parametrize("step", _STEPS)
def test_back_again_while_the_move_is_recorded(
    lab: Lab, small: tuple[str, str, Callable[[str], bool]], step: str
) -> None:
    old, new, is_all_in = small
    shutil.move(old, new)
    lab.refresh()
    beginning, number = _STEPS[step]
    with lab.at_step(beginning, lambda: shutil.move(new, old), number) as seen:
        lab.accept_moves()
    assert len(seen) >= number
    assert is_all_in(old)
    lab.restart()
    assert is_all_in(old)


@pytest.mark.parametrize("step", ["comparing", "sample", "old records"])
def test_on_to_a_third_place_while_the_move_is_recorded(
    lab: Lab, small: tuple[str, str, Callable[[str], bool]], step: str
) -> None:
    old, new, is_all_in = small
    third = os.path.join(lab.other_disk, "third", "small")
    os.makedirs(os.path.dirname(third))
    shutil.move(old, new)
    lab.refresh()
    with lab.at_step(_STEPS[step][0], lambda: shutil.move(new, third)):
        lab.accept_moves()
    (question,) = lab.questions("moved")
    assert (question["new_folder"], question["count"]) == (third, 3)
    assert lab.accept_moves() == "done"
    assert is_all_in(third)


@pytest.mark.parametrize("step", ["comparing", "new records", "old records"])
def test_only_one_file_goes_back(
    lab: Lab, small: tuple[str, str, Callable[[str], bool]], step: str
) -> None:
    old, new, _ = small

    def move_film_back() -> None:
        os.makedirs(old, exist_ok=True)
        shutil.move(rf"{new}\film.mp4", rf"{old}\film.mp4")

    shutil.move(old, new)
    lab.refresh()
    with lab.at_step(_STEPS[step][0], move_film_back):
        lab.accept_moves()
    lab.accept_moves()
    files = {rf"{old}\film.mp4", rf"{new}\a.bin", rf"{new}\sub\b.txt"}
    assert lab.files_in_vault() == files
    assert all(map(lab.is_safe, files))


def test_the_question_follows_the_files(
    lab: Lab,
    small: tuple[str, str, Callable[[str], bool]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lab.vault.changes, "SECONDS_BETWEEN_LOOKS", 1)
    old, new, is_all_in = small
    third = os.path.join(lab.other_disk, "third", "small")
    os.makedirs(os.path.dirname(third))
    shutil.move(old, new)
    lab.refresh()
    shutil.move(new, third)
    assert eventually(lambda: [q["new_folder"] for q in lab.questions("moved")] == [third])
    shutil.move(third, old)
    assert eventually(lambda: is_all_in(old))


def test_moved_during_the_upload(lab: Lab) -> None:
    old, new = lab.path("early"), os.path.join(lab.other_disk, "early")
    for name in ("film.mp4", "a.bin", "b.txt"):
        write(os.path.join(old, name), 2 * MB)
    with lab.at_step("Opening a small sample", lambda: shutil.move(old, new)):
        assert lab.upload(old) == "problem"
    assert "could not be read" in lab.report
    assert not lab.vault.state.unfinished
    lab.accept_moves()
    lab.upload(new)
    assert lab.files_in_vault() == {
        os.path.join(new, name) for name in ("film.mp4", "a.bin", "b.txt")
    }
    assert all(map(lab.is_safe, lab.files_in_vault()))
    assert lab.check_everything() == "done"


@pytest.mark.parametrize("is_found_in_time", [True, False])
def test_moved_file_is_not_offered_after_its_record_was_deleted(
    lab: Lab, monkeypatch: pytest.MonkeyPatch, is_found_in_time: bool
) -> None:
    """Deleted from Drive on purpose, so its new place is not a new file to upload."""
    monkeypatch.setattr(Changes, "SECONDS_BETWEEN_LOOKS", 1)
    old = write(lab.path("added", "a", "film.bin"), 300 * KB)
    new = lab.path("added", "b", "film.bin")
    assert lab.upload(lab.path("added")) == "done"
    may_search = threading.Event()
    ask_windows = Changes._ask_windows

    def ask_later(
        changes: Changes, lost: Iterable[str], disks: Mapping[int, str]
    ) -> dict[str, str]:
        may_search.wait(30)
        return ask_windows(changes, lost, disks)

    monkeypatch.setattr(Changes, "_ask_windows", ask_later)
    os.makedirs(os.path.dirname(new))
    os.rename(old, new)
    lab.vault.worker.add(Refresh())
    if is_found_in_time:
        may_search.set()
        assert eventually(lambda: lab.questions("moved"))
    else:
        assert eventually(lambda: lab.vault.changes.is_searching)
    lab.api.remove_from_cloud([to_vault(old)], "cloud", "DELETE", False)
    assert eventually(lambda: not lab.vault.catalog.latest)
    may_search.set()
    lab.wait()
    time.sleep(4)
    assert not lab.questions()
    assert lab.state(new) == "local"
