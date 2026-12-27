"""The cloud loses or changes data after a successful upload."""

import os
import shutil
from typing import Any

import pytest

from burrow.engine.verifying_proxy import VerifyingProxy
from burrow.paths import to_vault

from .lab import KB, MB, Lab, digest, write


@pytest.fixture
def files(lab: Lab) -> list[str]:
    folder = lab.path("files")
    files = [write(rf"{folder}\{name}", size) for name, size in _FILES.items()]
    assert lab.upload(folder) == "done"
    return files


_FILES = {"a.mp4": 3 * MB, "b.mp4": 1500 * KB, "c.bin": 500 * KB}


def _forget_cache(lab: Lab) -> None:
    shutil.rmtree(lab.app.folders.cache, ignore_errors=True)


def test_emptied_object_is_found_and_repaired(lab: Lab, files: list[str]) -> None:
    biggest = max(lab.cloud_objects(), key=os.path.getsize)
    write(biggest, b"")  # Its name is still in every listing.
    _forget_cache(lab)
    assert lab.check_everything() == "problem"
    damaged = [file for file in files if not lab.is_safe(file)]
    assert damaged

    lab.after(lambda: lab.api.remove_here(["/"], "", True))
    assert [file for file in files if os.path.exists(file)] == damaged

    assert lab.after(lambda: lab.api.upload(["/"], "")) == "done"
    assert all(map(lab.is_safe, damaged))
    assert lab.check_everything() == "done"


def test_one_flipped_bit_is_found_and_repaired(lab: Lab, files: list[str]) -> None:
    for path in lab.cloud_objects(at_least=200 * KB):
        with open(path, "r+b") as file:
            file.seek(os.path.getsize(path) // 2)
            byte = file.read(1)[0]
            file.seek(-1, os.SEEK_CUR)
            file.write(bytes([byte ^ 1]))
    _forget_cache(lab)
    assert lab.check_everything() == "problem"
    assert lab.after(lambda: lab.api.upload(["/"], "")) == "done"
    assert lab.check_everything() == "done"
    assert all(map(lab.is_safe, files))


def test_lost_key_file_is_written_again(lab: Lab, files: list[str]) -> None:
    """Without it, nobody could ever open the vault again."""
    repository = lab.vault.repository
    keys = lab.storage.list_folder(repository.lock_path(repository.path_of("keys")))
    for _, item in keys:
        os.remove(item.id)
    _forget_cache(lab)
    assert lab.check_everything() == "done"
    assert lab.restored_digest(files[0])
    assert len(repository.list_folder(repository.path_of("keys"))) == len(keys)


def test_intact_parts_of_a_damaged_piece_are_saved(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even when the line fails for a moment during the repair."""
    folder = lab.path("shared")
    names = [rf"{folder}\{number}.bin" for number in range(6)]
    for name in names:
        write(name, 3 * MB)
    assert lab.upload(folder) == "done"
    digests = {name: digest(name) for name in names}
    (piece,) = lab.cloud_objects(at_least=10 * MB)
    with open(piece, "r+b") as file:
        file.seek(100 * KB)
        file.write(b"broken")
    assert lab.check_everything() == "problem"
    # Now only one file is still here, and it can repair only itself.
    first = min(names, key=lambda name: _offset_in_piece(lab, name))
    for name in names:
        if name != first:
            os.remove(name)
    lab.refresh()

    ask, failures = VerifyingProxy._ask_rclone, iter([True, False, True])

    def fail_sometimes(proxy: VerifyingProxy, method: str, path: str, *args: Any, **kw: Any) -> Any:
        if method == "GET" and "/data/" in path and next(failures, False):
            raise OSError("cut off by the test")
        return ask(proxy, method, path, *args, **kw)

    monkeypatch.setattr(VerifyingProxy, "_ask_rclone", fail_sometimes)
    assert lab.after(lambda: lab.api.upload([to_vault(first)], "")) == "done"
    monkeypatch.undo()
    lab.check_everything()
    assert {name: lab.restored_digest(name) for name in names} == digests


def _offset_in_piece(lab: Lab, name: str) -> int:
    path, repository = to_vault(name), lab.vault.repository
    repository.index_ids()
    snapshot = lab.vault.catalog.latest[path].snapshot
    (node,) = repository.files_in(snapshot, only={path})
    return min(place.offset for place in repository.places_of(node.part_ids).values())
