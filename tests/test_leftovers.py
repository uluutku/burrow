"""What no file in the list needs: found, brought back, deleted."""

import os
import subprocess

import pytest

from burrow.jobs.leftovers import Leftover, RecoverLeftovers

from .lab import KB, MB, Lab, digest, eventually, write

_EVERYTHING = [kind.value for kind in Leftover if kind != Leftover.RECORDS]


def _scan(lab: Lab) -> dict[str, dict]:
    lab.after(lab.api.scan_leftovers)
    report = lab.vault.leftovers
    assert report
    return {item["kind"]: item for item in report.items}


@pytest.fixture
def kept(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr("burrow.jobs.remove.MOST_UNUSED", "0")
    file = write(lab.path("kept", "h.bin"), 40 * MB)
    assert lab.upload(lab.path("kept")) == "done"
    return file


def test_clean_vault_has_none(lab: Lab, kept: str) -> None:  # noqa: ARG001
    assert _scan(lab) == {}


def test_find_recover_and_delete(lab: Lab, kept: str) -> None:
    repository, engine = lab.vault.repository, lab.vault.engine
    # Files whose record is gone.
    lost = write(lab.path("lost", "x.bin"), 45 * MB)
    write(lab.path("lost", "y.txt"), b"bring me back")
    lost_digest = digest(lost)
    assert lab.upload(lab.path("lost")) == "done"
    snapshot = lab.vault.catalog.latest[_vault(lost)].snapshot
    engine.open()
    assert engine.run("forget", snapshot).ok
    lab.vault.catalog.take_off_list([f"{_vault(lab.path('lost'))}/"])
    # An upload that was killed halfway.
    half, before = write(lab.path("half.bin"), 150 * MB), lab.cloud_size()
    options = ("--pack-size", "32")
    process = engine.start(
        "backup", *options, half, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    assert eventually(lambda: lab.cloud_size() > before + 70 * MB, 60)
    engine.kill()
    process.wait()
    engine.close()
    # Things that somebody else put there.
    write(os.path.join(lab.cloud, "my notes.txt"), b"put here by hand")
    write(os.path.join(lab.cloud, "foreign", "inner", "picture.jpg"), 5000)
    os.makedirs(os.path.join(lab.cloud, "empty folder"))
    repository.put(f"ek/dizin/{'ab' * 32}", b"from the first version of this program")
    repository.put("repository/data/00/strange", b"strange but it opens")
    lab.refresh()
    assert lab.files_in_vault() == {kept}

    found = _scan(lab)
    assert found.keys() >= {"pieces", "remains", "extras", "unknown", "folders"}
    assert found["unknown"]["count"] == 3
    assert found["pieces"]["size"] > 60 * MB
    assert found["remains"]["size"] > 40 * MB

    target = lab.path("recovered")
    assert lab.run(RecoverLeftovers(target)) == "done"
    files = {n: os.path.join(f, n) for f, _, names in os.walk(target) for n in names}
    assert digest(files["x.bin"]) == lost_digest
    assert _read(files["y.txt"]) == b"bring me back"
    assert _read(files["my notes.txt"]) == b"put here by hand"
    assert _read(files["strange"]) == b"strange but it opens"
    assert "h.bin" not in files
    assert lab.files_in_vault() == {kept}

    _scan(lab)
    assert "error" in lab.api.delete_leftovers(_EVERYTHING, "")
    late = write(os.path.join(lab.cloud, "late.txt"), b"came after the scan")
    assert lab.after(lambda: lab.api.delete_leftovers(_EVERYTHING, "DELETE")) == "done"
    assert os.path.exists(late)
    assert not os.path.exists(os.path.join(lab.cloud, "my notes.txt"))
    assert not os.path.exists(os.path.join(lab.cloud, "foreign"))
    assert not os.path.exists(os.path.join(lab.cloud, "empty folder"))
    os.remove(late)
    assert _scan(lab) == {}
    assert lab.cloud_size() < 40 * MB + 500 * KB
    assert lab.check_everything() == "done"
    assert lab.restored_digest(kept) == digest(kept)


def _read(file: str) -> bytes:
    with open(file, "rb") as opened:
        return opened.read()


def _vault(file: str) -> str:
    from burrow.paths import to_vault

    return to_vault(file)
