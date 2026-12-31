"""A small video here and its original in Drive: what else can happen to the pair."""

import os

import pytest

from burrow.file_tree import FileState
from burrow.jobs import shrink
from burrow.paths import to_vault
from burrow.shrink_plan import plan_shrinking

from .clips import make_clip
from .lab import Lab, digest, eventually


@pytest.fixture
def film(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(shrink, "temporary_folder", lab.temporary_folder)
    film = make_clip(lab.path("films", "a film.mp4"))
    os.utime(film, (1.7e9, 1.7e9))  # A file that was just saved would have to wait.
    lab.upload(lab.path("films"))
    lab.refresh()
    _shrink(lab, film)
    assert lab.state(film) == FileState.SMALLER
    return film


def _shrink(lab: Lab, film: str) -> None:
    lab.vault.shrink_plan = plan_shrinking([film], lab.vault.encoder, {})
    lab.after(lab.api.shrink)


def test_damaged_original_can_be_replaced_by_hand(lab: Lab, film: str) -> None:
    path = to_vault(film)
    lab.vault.state.damaged_files = frozenset({path})
    lab.refresh()
    assert lab.after(lambda: lab.api.upload([path], "")) == "done"
    assert lab.is_safe(film)
    assert lab.restored_digest(film) == digest(film)


def test_pair_ends_with_the_copy_in_drive(lab: Lab, film: str) -> None:
    path = to_vault(film)
    lab.after(lambda: lab.api.remove_from_cloud([path], "", "DELETE", False))
    assert not lab.vault.state.smaller
    assert lab.state(film) == FileState.LOCAL
    lab.upload(lab.path("films"))
    assert lab.is_safe(film)
    assert lab.restored_digest(film) == digest(film)


def test_room_that_a_small_video_frees(lab: Lab, film: str) -> None:
    catalog = lab.vault.catalog
    path = to_vault(film)
    assert catalog.size_here(path) == os.path.getsize(film) < catalog.latest[path].size


def test_pair_that_is_not_known_here(lab: Lab, film: str) -> None:
    """A new key file, made with the recovery sheet. The original must not go at once."""
    lab.vault.state.smaller = {}
    lab.vault.save()
    lab.restart()
    assert lab.state(film) == FileState.CHANGED
    lab.app.keeping.keep(lab.vault, [lab.path("films")])
    lab.app.keeping.check_now()
    assert eventually(lambda: lab.is_safe(film), 60)
    lab.wait()
    (version,) = lab.api.get_versions(to_vault(film))["versions"]
    assert version["until"]
