"""What happens on a normal day: upload, check, remove here, get back."""

import os

import pytest

from burrow.api import Api
from burrow.jobs.upload import Uploader
from burrow.paths import to_vault

from .lab import KB, MB, PASSWORD, Lab, digest, write


@pytest.fixture
def films(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Uploaded files with difficult names, by short name."""
    monkeypatch.setattr(Uploader, "GROUP_BYTES", 3200 * KB)
    folder = lab.path("films")
    files = {
        "film": write(rf"{folder}\holiday [1].mp4", 3 * MB),
        "accents": write(rf"{folder}\çığ öğle.mp4", 1500 * KB),
        "deep": write(rf"{folder}\a folder\b.mp4", 500 * KB),
        "empty": write(rf"{folder}\empty.txt", b""),
    }
    assert lab.upload(folder) == "done"
    return files


def test_every_file_is_uploaded_and_verified(lab: Lab, films: dict[str, str]) -> None:
    assert lab.files_in_vault() == set(films.values())
    assert all(map(lab.is_safe, films.values()))


def test_nothing_readable_reaches_the_cloud(lab: Lab, films: dict[str, str]) -> None:
    with open(films["film"], "rb") as file:
        content = file.read()[1000:1064]
    for path in lab.cloud_objects():
        assert not any(word in path for word in (".mp4", "films", "holiday", "snapshots"))
        with open(path, "rb") as file:
            assert content not in file.read()


def test_key_file_reveals_nothing(lab: Lab) -> None:
    with open(lab.app.folders.key_file, "rb") as file:
        content = file.read()
    assert lab.vault.state.keys.restic.encode() not in content


def test_locking_hides_everything(lab: Lab, films: dict[str, str]) -> None:
    lab.app.lock()
    assert "error" in lab.api.list_folder("/", "", "")
    assert "error" in lab.api.unlock("wrong password")
    lab.call(lab.api.unlock(PASSWORD))
    lab.wait()
    assert all(map(lab.is_safe, films.values()))


def test_remove_here_and_get_back(lab: Lab, films: dict[str, str]) -> None:
    before = {file: digest(file) for file in films.values()}
    chosen = [lab.vault.catalog.tree.select([_vault(films[n])])[0] for n in ("film", "deep")]
    assert lab.after(lambda: lab.api.remove_here(chosen, "", False)) == "done"
    assert not os.path.exists(films["film"])
    assert lab.state(films["film"]) == lab.state(films["deep"]) == "cloud"
    assert lab.state(films["accents"]) == "both"
    assert lab.check_everything() == "done"
    assert lab.after(lambda: lab.api.restore(chosen, "", False)) == "done"
    assert {file: digest(file) for file in films.values()} == before


def test_changed_file_is_never_deleted_here(lab: Lab, films: dict[str, str]) -> None:
    write(films["accents"], 1500 * KB + 1)
    lab.refresh()
    assert lab.state(films["accents"]) == "changed"
    lab.after(lambda: lab.api.remove_here([_vault(films["accents"])], "", True))
    assert os.path.exists(films["accents"])
    assert lab.after(lambda: lab.api.upload([_vault(films["accents"])], "")) == "done"
    assert lab.is_safe(films["accents"])


def test_delete_from_cloud_needs_confirmation(lab: Lab, films: dict[str, str]) -> None:
    empty = [_vault(films["empty"])]
    assert "error" in lab.api.remove_from_cloud(empty, "", "", False)
    assert lab.after(lambda: lab.api.remove_from_cloud(empty, "", "DELETE", False)) == "done"
    assert films["empty"] not in lab.files_in_vault()
    assert os.path.exists(films["empty"])


def test_file_too_big_for_the_recycle_bin(
    lab: Lab, films: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("burrow.windows.recycle_bin_capacity", lambda _: 2 * MB)
    film = [_vault(films["film"])]
    assert lab.api.count_oversized(film, "") == {"count": 1, "size": 3 * MB}
    lab.after(lambda: lab.api.remove_here(film, "", False))
    assert os.path.exists(films["film"])
    lab.after(lambda: lab.api.remove_here(film, "", True))
    assert not os.path.exists(films["film"])
    assert lab.state(films["film"]) == "cloud"
    lab.refresh()
    assert not lab.questions("moved")  # Removed on purpose, so nobody searches for it.


def _vault(file: str) -> str:
    from burrow.paths import to_vault

    return to_vault(file)


def test_a_confirmed_deletion_survives_closing(
    lab: Lab, films: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen = to_vault(films["film"])
    monkeypatch.setattr(lab.vault.worker, "add", lambda *_, **__: None)  # Its turn never came.
    lab.api.remove_from_cloud([chosen], "", "DELETE", False)
    lab.app.close()
    lab.app = lab.start_app()
    lab.api = Api(lab.app)
    lab.app.unlock(PASSWORD)
    lab.wait()
    assert lab.files_in_vault() == set(films.values()) - {films["film"]}
    assert not lab.vault.state.removing
