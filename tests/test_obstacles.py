"""Drive is full, takes no more for today, or cannot be reached."""

import os
import time
from typing import Any

import pytest

from burrow.engine.verifying_proxy import VerifyingProxy
from burrow.jobs.upload import Upload
from burrow.paths import to_vault
from burrow.vault.storage import DriveError, LocalFolder

from .lab import KB, MB, Lab, digest, eventually, write


class ClosedLine:
    """Refuses pieces until it is opened again."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.is_closed = True
        monkeypatch.setattr(VerifyingProxy, "TRIES", 2)
        monkeypatch.setattr(VerifyingProxy, "SECONDS_BETWEEN_QUESTIONS", 1)
        ask_rclone = VerifyingProxy._ask_rclone

        def refuse_pieces(proxy: VerifyingProxy, method: str, path: str, *args: Any, **kw: Any):
            if self.is_closed and method == "POST" and "/data/" in path:
                raise OSError("refused by the test")
            return ask_rclone(proxy, method, path, *args, **kw)

        monkeypatch.setattr(VerifyingProxy, "_ask_rclone", refuse_pieces)


@pytest.fixture
def line(monkeypatch: pytest.MonkeyPatch) -> ClosedLine:
    return ClosedLine(monkeypatch)


def _obstacle(lab: Lab) -> str:
    upload = lab.api.get_state()["upload"]
    return upload["obstacle"] if upload else ""


@pytest.mark.parametrize(
    ("error", "obstacle"), [(DriveError(403), "limit"), (OSError("timed out"), "offline")]
)
def test_upload_waits_and_goes_on_by_itself(
    lab: Lab,
    line: ClosedLine,
    monkeypatch: pytest.MonkeyPatch,
    error: OSError,
    obstacle: str,
) -> None:
    write_object = LocalFolder.write

    def write_if_open(storage: LocalFolder, path: list[str], data: bytes) -> object:
        if line.is_closed:
            raise error
        return write_object(storage, path, data)

    monkeypatch.setattr(LocalFolder, "write", write_if_open)
    file = write(lab.path("files", "a.bin"), 40 * MB)
    lab.begin(Upload((file,)))
    assert eventually(lambda: _obstacle(lab) == obstacle, 40)
    time.sleep(2)
    assert lab.api.get_state()["job"] == "upload"
    line.is_closed = False
    assert lab.wait() == "done"
    assert lab.is_safe(file)
    assert not _obstacle(lab)


def test_drive_runs_full_during_the_upload(lab: Lab, line: ClosedLine) -> None:  # noqa: ARG001
    file = write(lab.path("files", "a.bin"), 40 * MB)
    lab.storage.pretended_free_bytes = 50 * MB
    lab.begin(Upload((file,)))
    assert eventually(lambda: _obstacle(lab) == "full", 40)
    lab.api.cancel()
    assert lab.wait() == "done"
    assert not lab.files_in_vault()


def test_too_little_room_in_drive_is_said_before_anything_is_sent(lab: Lab) -> None:
    write(lab.path("files", "a.bin"), 30 * MB)
    lab.storage.pretended_free_bytes = 10 * MB
    before = lab.cloud_size()
    assert lab.upload(lab.path("files")) == "problem"
    assert "too little room" in lab.report
    assert lab.cloud_size() < before + 100 * KB
    assert not lab.vault.state.unfinished


def test_too_little_room_here(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    file = write(lab.path("files", "a.bin"), 30 * MB)
    expected = digest(file)
    lab.upload(lab.path("files"))
    os.remove(file)
    lab.refresh()
    chosen = [to_vault(file)]
    monkeypatch.setattr("burrow.jobs.restore.KEPT_FREE", 10**18)
    assert lab.after(lambda: lab.api.restore(chosen, "", False)) == "problem"
    assert not os.path.exists(file)
    monkeypatch.undo()
    assert lab.after(lambda: lab.api.restore(chosen, "", False)) == "done"
    assert digest(file) == expected
