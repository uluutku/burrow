"""Cancelled and interrupted uploads leave nothing behind."""

import os
import subprocess

import pytest

from burrow.jobs.upload import Upload, Uploader

from .lab import KB, MB, PASSWORD, Lab, eventually, write


@pytest.fixture
def old_file(lab: Lab) -> str:
    file = write(lab.path("before", "old.bin"), 2 * MB)
    assert lab.upload(lab.path("before")) == "done"
    return file


def test_cancel_removes_what_went_up(
    lab: Lab, old_file: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Uploader, "GROUP_BYTES", 80 * MB)
    folder = lab.path("cancelled")
    for number in range(3):
        write(rf"{folder}\{number}.bin", 75 * MB)
    before = lab.cloud_size()
    lab.vault.state.sources = (*lab.vault.state.sources, folder)
    lab.begin(Upload((folder,)))
    # In the second group, so the first one is a snapshot already.
    assert eventually(lambda: lab.cloud_size() > before + 100 * MB, 60)
    lab.api.cancel()
    assert lab.wait() == "done"
    assert lab.cloud_size() < before + 100 * KB
    assert lab.files_in_vault() == {old_file}
    assert len(os.listdir(folder)) == 3
    assert not lab.vault.state.unfinished
    assert folder not in lab.vault.state.sources
    assert lab.check_everything() == "done"


def test_killed_restic_does_not_block_the_next_job(lab: Lab, old_file: str) -> None:
    file = write(lab.path("killed", "a.bin"), 150 * MB)
    engine, before = lab.vault.engine, lab.cloud_size()
    engine.open()
    process = engine.start("backup", file, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert eventually(lambda: lab.cloud_size() > before + 30 * MB)
    process.kill()
    process.wait()
    engine.close()
    # The open handle in ``process`` makes the dead program look alive to restic.
    assert lab.check_everything() == "done"
    assert process.returncode
    assert lab.files_in_vault() == {old_file}


def test_unfinished_clean_up_is_made_up_for_later(lab: Lab, old_file: str) -> None:
    before = lab.cloud_size()
    file = write(lab.path("late", "a.bin"), 60 * MB)
    job = Upload((file,))
    # Like a computer that is switched off right after "cancel".
    assert lab.run(job) == "done"
    lab.vault.state.snapshots_before_upload = tuple(lab.vault.state.snapshots_before_upload)
    job.on_cancel(lab.vault)
    lab.app.lock()
    lab.app.unlock(PASSWORD)
    assert lab.vault.state.cleanup_pending
    lab.wait()
    assert not lab.vault.state.cleanup_pending
    assert lab.files_in_vault() == {old_file}
    assert lab.cloud_size() < before + 100 * KB


def test_interrupted_upload_goes_on_at_the_next_start(lab: Lab, old_file: str) -> None:
    file = write(lab.path("resumed", "a.bin"), 3 * MB)
    lab.vault.state.unfinished = (file,)
    lab.vault.save()
    lab.restart()
    assert lab.files_in_vault() == {old_file, file}
    assert lab.is_safe(file)
    assert not lab.vault.state.unfinished


def test_vault_is_not_locked_during_an_upload(lab: Lab) -> None:
    file = write(lab.path("busy", "a.bin"), 100 * MB)
    lab.begin(Upload((file,)))
    assert eventually(lambda: lab.vault.worker.current is not None)
    assert "error" in lab.api.lock()
    assert lab.wait() == "done"
    lab.call(lab.api.lock())
