"""Videos are only replaced by something that was proven to be as good, whenever Burrow stops."""

import os
import subprocess
import sys
from collections.abc import Callable

import pytest

from burrow.file_tree import FileState
from burrow.jobs import shrink
from burrow.paths import UNFINISHED, to_vault
from burrow.shrink_plan import fingerprint, plan_shrinking
from burrow.video_rules import WhyNot

from . import crash
from .clips import PLAIN, codec_of, make_clip, plays, probe
from .lab import MB, PASSWORD, Lab, alter, digest, eventually


@pytest.fixture(autouse=True)
def temporary_files_stay_in_the_lab(
    lab_without_vault: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shrink, "temporary_folder", lab_without_vault.temporary_folder)


@pytest.fixture
def film(lab: Lab) -> str:
    return make_clip(lab.path("films", "a film.mp4"))


def _shrink(lab: Lab, *files: str) -> str | None:
    lab.vault.worker.result = None
    lab._has_unread_result = True
    lab.vault.make_smaller({file: fingerprint(file) for file in files})
    return lab.wait()


def _leftovers(lab: Lab) -> list[str]:
    names = [name for _, _, names in os.walk(lab.path("films")) for name in names]
    temporary = [n for _, _, names in os.walk(lab.path("temporary")) for n in names]
    return [name for name in names if name.endswith(UNFINISHED)] + temporary


@pytest.mark.parametrize("name", ["b.mp4", "b.mkv"])
def test_smaller_video_takes_the_place_of_the_old_one(lab: Lab, name: str) -> None:
    film = make_clip(lab.path("films", name))
    os.utime(film, (1.7e9, 1.7e9))
    before = os.path.getsize(film)
    assert _shrink(lab, film) == "done"
    assert codec_of(film) == "av1"
    assert plays(film)
    assert os.path.getsize(film) < before * 0.9
    assert os.path.getmtime(film) == 1.7e9
    assert [s["codec_name"] for s in probe(film)["streams"]] == ["av1", "aac"]
    assert not _leftovers(lab)
    assert not lab.vault.state.shrinking
    assert _shrink(lab, film) is None  # Nothing left to do, and nothing to say.


def _smaller(lab: Lab, film: str) -> tuple[str, str]:
    """A film whose original is in Drive. Returns the hashes of the original and the small one."""
    lab.upload(lab.path("films"))
    lab.refresh()
    original = digest(film)
    assert _shrink(lab, film) == "done"
    assert codec_of(film) == "av1"
    assert lab.state(film) == FileState.SMALLER
    return original, digest(film)


def test_original_stays_in_drive(lab: Lab, film: str) -> None:
    size = os.path.getsize(film)
    original, small = _smaller(lab, film)
    snapshots = set(lab.vault.catalog.snapshots)
    folder = lab.path("films")

    # Neither by hand, by the watcher nor by itself at night does the small one go up.
    assert lab.api._check_chosen([folder]) == {}
    lab.wait()
    lab.after(lambda: lab.api.upload([f"{to_vault(folder)}/"], ""))
    lab.app.keeping.keep(lab.vault, [folder])
    lab.app.keeping.check_now()
    assert eventually(lambda: lab.vault.state.keep_runs, 60)
    lab.wait()
    assert not lab.questions()
    lab.restart()
    assert set(lab.vault.catalog.snapshots) == snapshots
    assert lab.state(film) == FileState.SMALLER
    assert lab.api.get_state()["keeping"]["waiting"] == 0

    listed = lab.api.list_folder(f"{to_vault(folder)}/", "both", "")
    (file,) = listed["files"]
    assert (file["size"], file["size_here"]) == (size, os.path.getsize(film))
    assert file["verified"]
    assert listed["totals"]["in_cloud"]["size"] == listed["totals"]["both"]["size"] == size
    assert lab.check_everything() == "done"
    assert lab.restored_digest(film) == original
    assert digest(film) == small


def test_small_video_can_be_deleted_here(lab: Lab, film: str) -> None:
    original, _ = _smaller(lab, film)
    chosen = [to_vault(film)]
    with open(film, "rb") as file:
        content = file.read()
    alter(film, len(content) // 2, b"damaged")  # Neither size nor time shows it.
    assert lab.after(lambda: lab.api.remove_here(chosen, "", True)) == "problem"
    assert os.path.exists(film)
    alter(film, 0, content)
    assert lab.after(lambda: lab.api.remove_here(chosen, "", True)) == "done"
    assert not os.path.exists(film)
    assert lab.after(lambda: lab.api.restore(chosen, "", False)) == "done"
    assert digest(film) == original
    assert lab.is_safe(film)


def test_small_video_with_another_time(lab: Lab, film: str) -> None:
    _smaller(lab, film)
    os.utime(film, (1.6e9, 1.6e9))
    lab.refresh()
    assert lab.state(film) == FileState.SMALLER
    alter(film, 5000, b"not this")
    os.utime(film, (1.65e9, 1.65e9))
    lab.refresh()
    assert lab.state(film) == FileState.CHANGED


@pytest.mark.parametrize("by_itself", [False, True])
def test_edited_small_video_does_not_push_out_the_original(
    lab: Lab, film: str, by_itself: bool
) -> None:
    original, _ = _smaller(lab, film)
    with open(film, "ab") as file:
        file.write(b"edited")
    os.utime(film, (1.7e9, 1.7e9))
    lab.refresh()
    assert lab.state(film) == FileState.CHANGED
    chosen = [to_vault(film)]
    assert lab.api.summarize_selection(chosen, "")["originals_kept"] == 1
    if by_itself:
        lab.app.keeping.keep(lab.vault, [lab.path("films")])
        lab.app.keeping.check_now()
        assert eventually(lambda: lab.is_safe(film), 60)
        lab.wait()
    else:
        assert lab.after(lambda: lab.api.upload(chosen, "")) == "done"
    assert lab.is_safe(film)
    lab.vault.state.time_seen += 10**9
    lab.restart()
    (version,) = lab.api.get_versions(to_vault(film))["versions"]
    assert version["is_original"]
    lab.after(lambda: lab.api.restore_version(to_vault(film), version["snapshot"], False))
    (copy,) = [name for name in os.listdir(lab.path("films")) if "(" in name]
    assert digest(lab.path("films", copy)) == original


@pytest.mark.parametrize("moment", crash.MOMENTS)
def test_crash_loses_nothing(lab: Lab, film: str, moment: str) -> None:
    lab.upload(lab.path("films"))
    lab.refresh()
    original, snapshots = digest(film), set(lab.vault.catalog.snapshots)
    lab.app.lock()
    _crash(lab, film, moment)

    # Whole at once, before Burrow had a chance to make up for anything.
    assert (digest(film) != original) == (moment == "after replacing")
    assert plays(film)

    lab.app.unlock(PASSWORD)
    lab.wait()
    assert codec_of(film) == "av1"
    assert lab.state(film) == FileState.SMALLER
    lab.upload(lab.path("films"))
    assert set(lab.vault.catalog.snapshots) == snapshots
    assert lab.restored_digest(film) == original
    assert not _leftovers(lab)
    assert not lab.vault.state.shrinking
    assert not lab.vault.state.originals_in_drive
    assert not lab.vault.state.unfinished
    assert lab.check_everything() == "done"


def _crash(lab: Lab, film: str, moment: str, *options: str) -> None:
    command = [sys.executable, "-m", "tests.crash", lab.root, lab.other_disk, moment, film]
    assert subprocess.run([*command, *options], timeout=120).returncode == crash.CRASHED


def test_note_without_a_replacement_changes_nothing(
    lab: Lab, film: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The note is written first. If nothing follows, the original here is still the original."""
    lab.upload(lab.path("films"))
    lab.refresh()
    snapshots = set(lab.vault.catalog.snapshots)

    def fail(*_: object) -> None:
        raise OSError("in use")

    monkeypatch.setattr(shrink.os, "replace", _only_for(film, os.replace, fail))
    assert _shrink(lab, film) == "problem"
    assert to_vault(film) in lab.vault.state.smaller
    lab.restart()
    assert codec_of(film) == "h264"
    assert lab.is_safe(film)
    lab.upload(lab.path("films"))
    assert set(lab.vault.catalog.snapshots) == snapshots


def _only_for(target: str, original: Callable, other: Callable) -> Callable:
    return lambda a, b: (other if b == target else original)(a, b)


@pytest.mark.parametrize("obstacle", ["unverified", "bad piece", "offline"])
def test_without_proof_the_original_stays(
    lab: Lab, film: str, obstacle: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab.upload(lab.path("films"))
    lab.refresh()
    original = digest(film)
    if obstacle == "unverified":
        lab.vault.state.verified = {}
    elif obstacle == "bad piece":
        for path in lab.cloud_objects(at_least=MB):
            alter(path, 5000, b"damaged")
    else:

        def fail() -> None:
            raise OSError("offline")

        monkeypatch.setattr(lab.vault.engine, "open", fail)
    assert _shrink(lab, film) == "problem"
    assert (lab.vault.worker.result or {})["params"]["reason"] == shrink.Refusal.NOT_IN_DRIVE
    assert digest(film) == original
    assert not _leftovers(lab)
    assert not lab.vault.state.smaller


def test_original_goes_to_drive_first(lab: Lab, film: str) -> None:
    original = digest(film)
    lab.vault.shrink_plan = plan_shrinking([film], lab.vault.encoder, {})
    assert lab.after(lambda: lab.api.shrink(True)) == "done"
    assert lab.state(film) == FileState.SMALLER
    assert lab.restored_digest(film) == original


def test_upload_of_the_original_fails(lab: Lab, film: str, monkeypatch: pytest.MonkeyPatch) -> None:
    original = digest(film)
    monkeypatch.setattr(lab.storage, "free_bytes", lambda: 1)
    lab.vault.make_smaller({film: fingerprint(film)}, originals_first=True)
    assert lab.wait() == "problem"
    assert digest(film) == original
    assert (lab.vault.worker.result or {})["params"]["reason"] == shrink.Refusal.NOT_IN_DRIVE


def test_crash_while_the_original_goes_to_drive(lab: Lab, film: str) -> None:
    original = digest(film)
    lab.app.lock()
    _crash(lab, film, "uploading", "originals first")
    assert digest(film) == original
    lab.app.unlock(PASSWORD)
    lab.wait()
    assert lab.state(film) == FileState.SMALLER
    assert lab.restored_digest(film) == original
    assert not lab.vault.state.unfinished


def test_cancel_keeps_the_old_file(lab: Lab, film: str) -> None:
    second, original = make_clip(lab.path("films", "second.mp4")), digest(film)
    with lab.while_encoding(lab.api.cancel):
        assert _shrink(lab, film, second) == "done"
    assert lab.report == "Cancelled."
    assert digest(film) == original
    assert codec_of(second) == "h264"
    assert not lab.vault.state.shrinking
    assert not _leftovers(lab)


def test_changed_file_is_not_touched(lab: Lab, film: str) -> None:
    def change() -> None:
        with open(film, "ab") as file:
            file.write(b"more")

    seen = fingerprint(film)
    with lab.while_encoding(change):
        lab.vault.make_smaller({film: seen})
        assert lab.wait() == "problem"
    assert codec_of(film) == "h264"
    assert not _leftovers(lab)

    # And not even looked at closely when it changed before its turn came.
    lab.vault.make_smaller({film: seen})
    lab.wait()
    assert (lab.vault.worker.result or {})["params"]["reason"] == shrink.Refusal.CHANGED


@pytest.mark.parametrize("damage", ["cut off", "altered", "without sound"])
def test_bad_result_does_not_replace_the_file(
    lab: Lab, film: str, damage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    encoder, original = lab.vault.encoder, digest(film)
    make_smaller = encoder.make_smaller

    def make_badly(source: str, target: str, on_progress: object) -> bool:
        if damage == "without sound":
            make_clip(target, "-an", "-c:v", "libaom-av1", "-cpu-used", "8")
            return True
        assert make_smaller(source, target, on_progress)  # type: ignore[arg-type]
        if damage == "cut off":
            os.truncate(target, os.path.getsize(target) // 2)
        else:
            alter(target, os.path.getsize(target) // 3, os.urandom(20_000))
        return True

    monkeypatch.setattr(encoder, "make_smaller", make_badly)
    assert _shrink(lab, film) == "problem"
    assert (lab.vault.worker.result or {})["params"]["reason"] == shrink.Refusal.BAD_RESULT
    assert digest(film) == original
    assert not _leftovers(lab)


def test_damaged_copy_does_not_replace_the_file(
    lab: Lab, film: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = digest(film)
    fsync = os.fsync

    def write_badly(descriptor: int) -> None:
        os.lseek(descriptor, 5000, os.SEEK_SET)
        os.write(descriptor, b"not this")
        fsync(descriptor)

    monkeypatch.setattr(shrink.os, "fsync", write_badly)
    assert _shrink(lab, film) == "problem"
    assert digest(film) == original
    assert not _leftovers(lab)


def test_video_that_does_not_get_smaller_is_remembered(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    film = make_clip(lab.path("films", "tight.mp4"), "-c:v", "libx264", "-crf", "45", "-an")
    original = digest(film)
    # An estimate can be wrong, and only the attempt shows it.
    monkeypatch.setattr("burrow.video_rules.expected_size", lambda _: 1)
    monkeypatch.setattr("burrow.shrink_plan.expected_size", lambda _: 1)
    assert plan_shrinking([film], lab.vault.encoder, {}).videos
    assert _shrink(lab, film) == "done"
    assert (lab.vault.worker.result or {})["params"]["unsuitable"] == 1
    assert digest(film) == original
    lab.restart()
    plan = plan_shrinking([film], lab.vault.encoder, lab.vault.notes.incompressible)
    assert plan.left_alone == {WhyNot.LITTLE_SAVING: 1}


def test_only_own_files_are_replaced(lab: Lab, film: str, monkeypatch: pytest.MonkeyPatch) -> None:
    twin = lab.path("films", "twin.mp4")
    os.link(film, twin)
    assert _shrink(lab, film) == "problem"
    assert codec_of(film) == "h264"
    os.remove(twin)
    monkeypatch.setattr("burrow.windows.is_fixed_drive", lambda _: False)
    assert _shrink(lab, film) == "problem"
    assert (lab.vault.worker.result or {})["params"]["reason"] == shrink.Refusal.NOT_OWN_FILE
    assert codec_of(film) == "h264"


def test_file_in_use_stays(lab: Lab, film: str) -> None:
    with open(film, "rb"):
        assert _shrink(lab, film) == "problem"
    assert codec_of(film) == "h264"
    assert not _leftovers(lab)


def test_disk_without_room(lab: Lab, film: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shrink, "KEPT_FREE", 10**15)
    assert _shrink(lab, film) == "problem"
    assert (lab.vault.worker.result or {})["params"]["reason"] == shrink.Refusal.NO_ROOM
    assert codec_of(film) == "h264"


def test_videos_get_smaller_before_their_upload(lab: Lab, film: str) -> None:
    text = lab.path("films", "notes.txt")
    with open(text, "wb") as file:
        file.write(os.urandom(MB))
    question = lab.call(lab.api._check_chosen([lab.path("films")]))
    assert question["videos"] == 1
    plan = lab.call(lab.api.plan_shrinking_of_chosen())
    assert (plan["count"], plan["in_drive"], plan["left_alone"]) == (1, 0, [])
    assert plan["size"] == os.path.getsize(film) > plan["size_after"]
    assert lab.after(lambda: lab.api.confirm_upload(False, True)) == "done"
    assert codec_of(film) == "av1"
    assert lab.is_safe(film)
    assert lab.is_safe(text)
    assert len(lab.vault.catalog.snapshots) == 2  # The old version never went to Drive.


def test_selected_videos(lab: Lab, film: str) -> None:
    lab.upload(lab.path("films"))
    already = make_clip(lab.path("films", "new.mp4"), "-c:v", "libx265", "-an", *PLAIN[4:6])
    lab.refresh()
    assert eventually(lambda: lab.state(already) == "local")
    folder = [f"{to_vault(lab.path('films'))}/"]
    assert lab.call(lab.api.summarize_selection(folder, ""))["videos_here"] == 2
    plan = lab.call(lab.api.plan_shrinking(folder, "", False))
    assert (plan["count"], plan["in_drive"]) == (1, 1)
    assert [item["count"] for item in plan["left_alone"]] == [1]
    lab.after(lab.api.shrink)
    assert codec_of(film) == "av1"
    assert codec_of(already) == "hevc"
    assert lab.state(film) == FileState.SMALLER
