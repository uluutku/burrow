"""Videos out of the vault over a slow, imitated line."""

import os
import random
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request

import pytest

from burrow.jobs.previews import PrepareToWatch
from burrow.paths import to_vault
from burrow.player.player import WindowTexts
from burrow.player.stream import DATA_EXTENSION, Stream
from burrow.vault.extras import Kind

from .lab import MB, PASSWORD, PROGRAMS, Lab, eventually, write


def _slow_line(lab: Lab, bytes_per_second: float, delay_seconds: float = 0.3) -> None:
    lab.storage.bytes_per_second = bytes_per_second
    lab.storage.delay_seconds = delay_seconds


class Film:
    """An uploaded file that is read through the video server."""

    SIZE = 40 * MB

    def __init__(self, lab: Lab) -> None:
        self.lab = lab
        file = write(lab.path("films", "a.mp4"), self.SIZE)
        assert lab.upload(lab.path("films")) == "done"
        with open(file, "rb") as opened:
            self.content = opened.read()
        self.path = to_vault(file)
        self.key = lab.vault.catalog.content_keys[self.path]
        self.map = lab.vault.part_map_of(self.path)
        self.buffer = lab.vault.player.buffer
        self.buffer.clear()
        self.stream = self.open()
        self.url = lab.vault.player.server.url_of(self.key)
        _slow_line(lab, 20 * MB)

    def open(self) -> Stream:
        self.stream = self.buffer.open_stream(self.key, self.lab.vault.repository, self.map)
        return self.stream

    def read(self, start: int, end: int) -> bytes:
        headers = {"Range": f"bytes={start}-{end - 1}"}
        request = urllib.request.Request(self.url, headers=headers)
        with urllib.request.urlopen(request, timeout=60) as answer:
            return answer.read()

    def is_right(self, start: int, end: int) -> bool:
        return self.read(start, end) == self.content[start:end]


@pytest.fixture
def film(lab: Lab) -> Film:
    return Film(lab)


def test_every_byte_is_right(film: Film) -> None:
    started = time.time()
    assert film.is_right(0, 100_000)
    assert time.time() - started < 4
    for _ in range(4):
        start = random.randrange(film.SIZE - 300_000)
        assert film.is_right(start, start + 300_000)
    film.stream.bytes_ahead = film.SIZE
    assert film.is_right(0, film.SIZE)
    received = film.lab.storage.bytes_read
    assert film.is_right(5, MB)
    assert film.lab.storage.bytes_read == received  # Nothing is fetched twice.


def test_buffer_is_locked_and_its_damage_is_noticed(film: Film) -> None:
    film.stream.bytes_ahead = film.SIZE
    assert film.is_right(0, film.SIZE)
    film.buffer.release(film.key)
    path = os.path.join(film.buffer.folder, film.key + DATA_EXTENSION)
    with open(path, "r+b") as file:
        assert film.content[MB : MB + 64] not in file.read()
        file.seek(film.map.buffer_offset[3] + 999)
        file.write(b"broken")
    stream = film.open()
    assert stream.missing_bytes(0) == 0  # Used again after a restart.
    assert film.is_right(film.map.start[3], film.map.start[4])


def test_watched_parts_give_their_room_back(film: Film, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("burrow.player.stream._KEPT_BEHIND", 5 * MB)
    film.stream.bytes_ahead = film.SIZE
    assert film.is_right(0, film.SIZE)
    film.stream.position = len(film.map) - 1
    film.stream.drop_watched()
    assert film.stream.bytes_here < 10 * MB
    assert film.is_right(0, 100)


def test_only_with_the_key_in_the_address(film: Film) -> None:
    token = film.url.split("/")[-2]
    for url in (film.url[:-3] + "abc", film.url.replace(token, "x" * len(token))):
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(url)
        assert error.value.code == 404


def test_second_reader_does_not_starve_the_first(film: Film) -> None:
    film.stream.bytes_ahead = 4 * MB
    results: list[bool] = []
    reader = threading.Thread(
        target=lambda: results.append(film.is_right(film.SIZE - 1000, film.SIZE))
    )
    reader.start()
    time.sleep(0.2)
    for _ in range(20):
        film.read(0, 1000)
        time.sleep(0.05)
    reader.join(15)
    assert results == [True]


# ---------------------------------------------------------------- real videos in a hidden mpv


def _make_video(path: str, seconds: int, bits_per_second: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    rate = ("-b:v", bits_per_second, "-minrate", bits_per_second, "-maxrate", bits_per_second)
    command = [
        *(rf"{PROGRAMS}\ffmpeg.exe", "-v", "error", "-f", "lavfi"),
        *("-i", f"testsrc2=size=640x360:rate=25:duration={seconds}"),
        *("-c:v", "libx264", "-preset", "ultrafast", *rate, "-bufsize", bits_per_second),
        *("-x264-params", "nal-hrd=cbr", "-pix_fmt", "yuv420p", path),
    ]
    subprocess.run(command, check=True)
    return path


def _upload_and_forget(lab: Lab, video: str) -> str:
    """The film is only in the cloud afterwards, and nothing of it is in the buffer."""
    assert lab.upload(os.path.dirname(video)) == "done"
    os.remove(video)
    lab.refresh()
    assert lab.state(video) == "cloud"
    lab.vault.player.buffer.clear()
    return to_vault(video)


def _position(lab: Lab) -> float:
    film = lab.vault.player.state
    return film.position if film else 0


def test_watch_from_the_cloud(lab: Lab) -> None:
    path = _upload_and_forget(lab, _make_video(lab.path("films", "a.mp4"), 60, "4M"))
    key = lab.vault.catalog.content_keys[path]
    preview = lab.api.get_previews([key])[key]
    assert preview["picture"].startswith("data:image/jpeg")
    assert 59 < preview["duration"] < 61
    assert len(lab.api.get_frames(key)["frames"]) == 8

    _slow_line(lab, 6 * MB)
    lab.call(lab.api.watch(path, {}))
    assert eventually(lambda: _position(lab) > 1)
    playback = lab.vault.player._playback
    assert playback
    assert playback._mpv
    playback._mpv.set("time-pos", 40)
    assert eventually(lambda: _position(lab) > 41)
    playback._mpv.set("time-pos", 59)
    assert eventually(lambda: lab.vault.player.state is None)  # The end is not an error.


def test_film_that_is_faster_than_the_line(lab: Lab) -> None:
    path = _upload_and_forget(lab, _make_video(lab.path("films", "big.mp4"), 20, "24M"))
    _slow_line(lab, 2 * MB)
    lab.vault.watch(path, WindowTexts())
    assert eventually(lambda: (lab.api.get_state()["film"] or {})["phase"] == "waiting", 30)
    assert lab.api.get_state()["film"]["seconds_left"] > 5
    lab.api.play_now()
    assert eventually(lambda: _position(lab) > 0.5, 30)
    lab.api.close_film()
    assert lab.api.get_state()["film"] is None


def test_prepared_film_opens_without_the_internet(lab: Lab) -> None:
    path = _upload_and_forget(lab, _make_video(lab.path("films", "a.mp4"), 20, "4M"))
    assert lab.run(PrepareToWatch((path,))) == "done"
    (file,) = lab.api.list_folder(f"{path.rsplit('/', 1)[0]}/", "", "")["files"]
    assert file["is_prepared"]
    shutil.move(lab.cloud, f"{lab.cloud} away")
    lab.call(lab.api.watch(path, {}))
    assert eventually(lambda: _position(lab) > 1)
    lab.api.close_film()
    shutil.move(f"{lab.cloud} away", lab.cloud)


def test_new_computer_has_list_and_pictures_from_the_cloud(lab: Lab) -> None:
    path = _upload_and_forget(lab, _make_video(lab.path("films", "a.mp4"), 10, "2M"))
    key = lab.vault.catalog.content_keys[path]
    lab.app.lock()
    shutil.rmtree(lab.app.folders.extras)
    shutil.rmtree(lab.app.folders.cache)
    os.remove(lab.app.folders.packs)
    lab.app.unlock(PASSWORD)
    lab.wait()
    assert lab.vault.extras.has(Kind.PREVIEWS, key)
    assert len(lab.vault.extras.read_frames(key)) == 8


def test_running_film_keeps_the_vault_open(lab: Lab) -> None:
    video = _make_video(lab.path("films", "a.mp4"), 60, "1M")
    lab.upload(os.path.dirname(video))
    lab.call(lab.api.watch(to_vault(video), {}))
    assert eventually(lambda: _position(lab) > 0.5)
    lab.app.LOCK_AFTER_SECONDS = 3  # type: ignore[misc]
    time.sleep(6)
    assert lab.app.vault
    playback = lab.vault.player._playback
    assert playback
    assert playback._mpv
    playback._mpv.set("pause", True)
    assert eventually(lambda: lab.app.vault is None, 10)


def test_pictures_that_are_missing_are_made_once(lab: Lab) -> None:
    """Previews and frames are two jobs. They must not give way to each other for ever."""
    for name in ("a", "b"):
        _make_video(lab.path("films", f"{name}.mp4"), 8, "1M")
    assert lab.upload(lab.path("films")) == "done"
    vault = lab.vault
    for kind in (Kind.PREVIEWS, Kind.FRAMES):
        shutil.rmtree(vault.extras.path(kind))
        for _, item in vault.repository.list_folder(f"extras/{kind}"):
            vault.repository.storage.delete(item.id)
    vault.request_previews()
    lab.wait(30)
    assert len(vault.extras.names(Kind.PREVIEWS)) == len(vault.extras.names(Kind.FRAMES)) == 2
