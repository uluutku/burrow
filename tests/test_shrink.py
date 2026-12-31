"""Videos are only replaced by something that was proven to be as good, whenever Burrow stops."""

import os
import subprocess
import sys

import pytest

from burrow.jobs import shrink
from burrow.jobs.upload import Upload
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


def test_new_version_follows_to_drive(lab: Lab, film: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("burrow.jobs.remove.MOST_UNUSED", "0")
    assert lab.upload(lab.path("films")) == "done"
    lab.refresh()
    original = digest(film)

    # Until the new version is verified in Drive, the old one stays there.
    with monkeypatch.context() as offline:
        offline.setattr(Upload, "run", lambda *_: None)
        _shrink(lab, film)
    assert lab.state(film) == "changed"
    assert lab.vault.state.unfinished == (film,)
    assert lab.restored_digest(film) == original

    lab.restart()
    assert lab.is_safe(film)
    assert lab.restored_digest(film) == digest(film) != original
    copies = sum(to_vault(film) in s.files for s in lab.vault.catalog.snapshots.values())
    assert copies == 1


@pytest.mark.parametrize("moment", crash.MOMENTS)
def test_crash_loses_nothing(lab: Lab, film: str, moment: str) -> None:
    lab.upload(lab.path("films"))
    lab.refresh()
    original = digest(film)
    lab.app.lock()
    command = [sys.executable, "-m", "tests.crash", lab.root, lab.other_disk, moment, film]
    assert subprocess.run(command, timeout=120).returncode == crash.CRASHED

    # Whole at once, before Burrow had a chance to make up for anything.
    is_replaced = moment in ("after replacing", "uploading")
    assert (digest(film) != original) == is_replaced
    assert plays(film)

    lab.app.unlock(PASSWORD)
    lab.wait()
    assert codec_of(film) == "av1"
    assert lab.is_safe(film)
    assert lab.restored_digest(film) == digest(film)
    assert not _leftovers(lab)
    assert not lab.vault.state.shrinking
    assert not lab.vault.state.unfinished
    assert lab.check_everything() == "done"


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
    assert lab.is_safe(film)
