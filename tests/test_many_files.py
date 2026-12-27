"""Thousands of small files with names that restic's patterns cannot express."""

import os
import shutil

import pytest

from burrow.jobs.restore import Restore
from burrow.jobs.upload import Uploader
from burrow.paths import to_vault, to_windows

from .lab import Lab, write

_COUNT = 2000


def test_many_small_files(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Uploader, "GROUP_FILES", 800)
    top = lab.path("pictures")
    for number in range(_COUNT):
        write(rf"{top}\y{number % 8}\a$ {number % 5}\r{number} #é.jpg", 1500)
    folder = f"{to_vault(top)}/"
    assert lab.upload(top) == "done"
    tree = lab.vault.catalog.tree
    assert tree.summarize_selection([folder])["both"]["count"] == _COUNT

    listed = lab.api.list_folder(folder, "", "")
    assert len(listed["folders"]) == 8
    assert sum(item["count"] for item in listed["folders"]) == _COUNT
    assert all(item["verified"] for item in listed["folders"])
    found = lab.api.list_folder("/", "", "r")
    assert (len(found["files"]), found["files_not_shown"]) == (1000, _COUNT - 1000)

    # A folder that is gone here comes back.
    lost = [path for path in lab.vault.catalog.latest if "/y7/" in path]
    shutil.rmtree(rf"{top}\y7")
    lab.refresh()
    assert lab.vault.catalog.tree.summarize_selection([folder])["cloud"]["count"] == len(lost)
    assert lab.after(lambda: lab.api.restore([folder], "", False)) == "done"
    assert all(os.path.getsize(to_windows(path)) == 1500 for path in lost)

    # A few files into another folder.
    elsewhere = lab.path("elsewhere")
    assert lab.run(Restore(tuple(lost[:3]), elsewhere)) == "done"
    assert sum(len(names) for _, _, names in os.walk(elsewhere)) == 3

    # One whole folder and scattered files out of Drive.
    scattered = [path for path in sorted(lab.vault.catalog.latest) if "/y6/" in path][::2]
    chosen = [f"{folder}y5/", *scattered]
    assert lab.after(lambda: lab.api.remove_from_cloud(chosen, "", "DELETE", False)) == "done"
    left = _COUNT - _COUNT // 8 - len(scattered)
    assert lab.vault.catalog.tree.summarize_selection([folder])["both"]["count"] == left
    assert len(lab.files_in_vault()) == left

    # The lists of names for restic must not stay on the disk.
    assert not [name for name in os.listdir(lab.profile) if name.endswith(".tmp")]
