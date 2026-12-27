"""New, changed and touched files in added folders."""

import os
import shutil
import time

import pytest

from burrow.jobs import upload
from burrow.paths import to_vault

from .lab import KB, MB, Lab, digest, eventually, write


@pytest.fixture
def folder(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr("burrow.jobs.remove.MOST_UNUSED", "0")
    monkeypatch.setattr(lab.vault.changes, "SECONDS_BETWEEN_LOOKS", 1)
    folder = lab.path("documents")
    write(rf"{folder}\report.bin", 20 * MB)
    write(rf"{folder}\steady.bin", 2 * MB)
    assert lab.upload(folder) == "done"
    lab.refresh()
    return folder


def test_older_versions_go_after_a_yes(lab: Lab, folder: str) -> None:
    report, size = rf"{folder}\report.bin", lab.cloud_size()
    assert lab.vault.state.prune_old_versions  # There was nothing old to ask about.
    lab.vault.state.prune_old_versions = False
    write(report, 20 * MB)
    later = time.time() + 100
    os.utime(report, (later, later))
    assert lab.call(lab.api._check_chosen([folder]))["changed"] == 1
    lab.after(lambda: lab.api.confirm_upload(False))
    (question,) = lab.questions("old-versions")
    assert question["count"] == 1
    assert lab.cloud_size() > size + 19 * MB  # Not deleted without being asked.

    assert lab.after(lambda: lab.api.answer_old_versions(True)) == "done"
    assert lab.cloud_size() < size + MB
    assert not lab.questions("old-versions")
    assert lab.check_everything() == "done"
    assert lab.restored_digest(report) == digest(report)

    write(report, 21 * MB)
    lab.refresh()
    lab.after(lambda: lab.api.upload([to_vault(report)], ""))
    assert lab.cloud_size() < size + 3 * MB  # From now on without a question.
    assert lab.restored_digest(report) == digest(report)


def test_unverified_version_does_not_replace_the_old_one(
    lab: Lab, folder: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = rf"{folder}\report.bin"
    known = set(lab.vault.repository.packs.snapshot())
    write(report, 22 * MB)
    lab.refresh()

    def one_new_piece_is_damaged(work: object) -> list[str]:  # noqa: ARG001
        return [p for p in lab.vault.repository.packs.snapshot() if p not in known][:1]

    monkeypatch.setattr(upload, "compare_packs", one_new_piece_is_damaged)
    chosen = [to_vault(report)]
    assert lab.after(lambda: lab.api.upload(chosen, "")) == "problem"
    monkeypatch.undo()
    monkeypatch.setattr("burrow.jobs.remove.MOST_UNUSED", "0")
    assert _copies(lab, report) == 2
    lab.after(lambda: lab.api.upload(chosen, ""))
    lab.check_everything()
    lab.refresh()
    assert _copies(lab, report) == 1
    assert lab.restored_digest(report) == digest(report)


def _copies(lab: Lab, file: str) -> int:
    return sum(to_vault(file) in s.files for s in lab.vault.catalog.snapshots.values())


def test_only_the_time_differs(lab: Lab, folder: str) -> None:
    steady = rf"{folder}\steady.bin"
    os.utime(steady, (1.6e9, 1.6e9))
    lab.refresh()
    assert lab.state(steady) == "both"
    lab.restart()
    assert lab.state(steady) == "both"
    assert not lab.vault.catalog.unclear_times
    with open(steady, "r+b") as file:
        first = file.read(1)[0]
        file.seek(0)
        file.write(bytes([first ^ 1]))
    os.utime(steady, (1.7e9, 1.7e9))
    lab.refresh()
    assert lab.state(steady) == "changed"


def test_new_file_is_reported_when_it_is_complete(lab: Lab, folder: str) -> None:
    new = rf"{folder}\new.mp3"
    with open(new, "wb") as file:
        for _ in range(8):
            file.write(os.urandom(100 * KB))
            file.flush()
            assert not lab.questions("new")
            time.sleep(0.5)
    assert eventually(lambda: lab.questions("new"))
    assert lab.questions("new")[0]["count"] == 1
    assert lab.after(lambda: lab.api.answer_new_files(True)) == "done"
    assert lab.is_safe(new)


def test_no_means_no(lab: Lab, folder: str) -> None:
    write(rf"{folder}\unwanted.txt", b"x")
    assert eventually(lambda: lab.questions("new"))
    lab.api.answer_new_files(False)
    steady = [to_vault(rf"{folder}\steady.bin")]
    lab.after(lambda: lab.api.remove_from_cloud(steady, "", "DELETE", False))
    time.sleep(4)
    # Neither the refused one nor the one that was taken out of Drive on purpose.
    assert not lab.questions("new")


def test_same_content_in_two_places_counts_once(lab: Lab, folder: str) -> None:  # noqa: ARG001
    before = lab.api.list_folder("/", "", "")["totals"]["in_cloud"]["size"]
    write(lab.path("twice", "a.bin"), 5 * MB)
    shutil.copytree(lab.path("twice"), lab.path("again"))
    assert lab.upload(lab.path("twice"), lab.path("again")) == "done"
    listed = lab.api.list_folder("/", "", "")
    assert listed["totals"]["in_cloud"]["size"] == before + 5 * MB
    assert listed["duplicate_bytes"] == 5 * MB


def test_places_off_the_list(lab: Lab, folder: str) -> None:
    other = lab.path("project")
    files = [write(rf"{other}\{name}", 100 * KB) for name in ("a.bin", "b.bin", r"sub\c.bin")]
    lab.upload(other)
    place = f"{to_vault(other)}/"
    lab.after(lambda: lab.api.remove_from_cloud([place], "", "DELETE", False))
    assert lab.state(files[0]) == "local"
    lab.after(lambda: lab.api.take_off_list([f"{place}sub/", to_vault(files[1])]))
    lab.restart()
    assert [lab.state(file) for file in files] == ["local", None, None]
    lab.after(lambda: lab.api.take_off_list([place]))
    assert lab.state(files[0]) is None
    assert all(map(os.path.exists, files))
    assert lab.state(rf"{folder}\steady.bin") == "both"

    lab.upload(other)  # Added again: all of it is back.
    assert all(map(lab.is_safe, files))
    lab.after(lambda: lab.api.remove_from_cloud([place], "", "DELETE", True))
    assert [lab.state(file) for file in files] == [None] * 3
    lab.after(lambda: lab.api.take_off_list([f"{to_vault(folder)}/"]))
    assert lab.state(rf"{folder}\steady.bin") == "both"  # What is in Drive stays listed.


def test_files_stay_verified_after_their_neighbours_were_deleted(lab: Lab) -> None:
    folder = lab.path("many")
    files = [write(rf"{folder}\{number}.bin", 200 * KB) for number in range(4)]
    lab.upload(folder)
    for file in files[:2]:
        chosen = [to_vault(file)]
        lab.after(lambda chosen=chosen: lab.api.remove_from_cloud(chosen, "", "DELETE", False))
        assert all(map(lab.is_safe, files[2:]))
        known = lab.vault.file_ids.read_all()
        assert all(to_vault(file) in known for file in files[2:])
