"""Decides when a film can start, and pauses it when the line falls behind."""

import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any, NamedTuple

from ..messages import DamagedError, MissingError
from ..vault.part_map import PartMap
from ..vault.repository import Repository
from .buffer import VideoBuffer
from .line_speed import LineSpeed
from .media import VideoProbe
from .mpv import Mpv
from .server import VideoServer
from .stream import MB, Problem, Stream

_LOOK_EVERY = 0.4
_UNKNOWN_LINE = 4 * MB
_LARGE_PICTURE = 9_000_000  # Pixels. Above 4K only Vulkan shows every frame in time.
_DIRECT3D = ("--gpu-api=d3d11", "--hwdec=d3d11va,auto-safe")
_VULKAN = ("--gpu-api=vulkan,d3d11", "--hwdec=vulkan,d3d11va,auto-safe")


class Phase(StrEnum):
    PREPARING = "preparing"
    # The line is too slow for this film, so more has to arrive first.
    WAITING = "waiting"
    OPENING = "opening"
    PLAYING = "playing"


class PlayError(StrEnum):
    MOVED = "moved"
    DAMAGED = "damaged"
    NO_ROOM = "no-room"
    NOT_PLAYABLE = "not-playable"
    OFFLINE = "offline"


@dataclass
class PlayState:
    """What the page shows about the film."""

    path: str
    name: str
    phase: Phase = Phase.PREPARING
    problem: PlayError | None = None
    is_offline: bool = False
    bytes_ready: int = 0
    bytes_needed: float = 0
    bytes_per_second: float = 0
    seconds_left: float = 0
    position: float = 0
    duration: float = 0

    @property
    def is_preparing(self) -> bool:
        return self.phase in (Phase.PREPARING, Phase.WAITING) and not self.problem

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WindowTexts:
    """Shown inside mpv's window, in the language of the page."""

    loading: str = "Loading…"
    waiting: str = "Downloading, so that it can play through without a stop"
    no_connection: str = "Waiting for the internet"
    skip: str = "Press space to play right away"


class Video(NamedTuple):
    path: str
    name: str
    duration: float = 0
    pixels: int = 0
    # Set when the file is on this computer. Otherwise the parts come from the vault.
    file: str = ""
    key: str = ""
    find_parts: Callable[[bool], PartMap] | None = None


class Player:
    """At most one film at a time."""

    def __init__(
        self,
        programs: str,
        repository: Repository,
        buffer_folder: str,
        buffer_limit: int,
        note: Callable[[str], None],
        extra_options: tuple[str, ...] = (),
    ) -> None:
        self.line = LineSpeed()
        self.buffer = VideoBuffer(buffer_folder, buffer_limit, self.line, note)
        self.server = VideoServer(self.buffer.stream)
        self.probe = VideoProbe(programs)
        self.programs = programs
        self.repository = repository
        self.note = note
        self.extra_options = extra_options
        self.texts = WindowTexts()
        self._playback: _Playback | None = None

    @property
    def state(self) -> PlayState | None:
        playback = self._playback
        return playback.state if playback else None

    @property
    def watched_path(self) -> str:
        state = self.state
        return state.path if state else ""

    def play(self, video: Video, on_end: Callable[[], None] = lambda: None) -> None:
        self.stop()
        playback = _Playback(self, video)

        def run() -> None:
            try:
                playback.run()
            finally:
                if self._playback is playback and not playback.state.problem:
                    self._playback = None  # A problem stays visible until it is dismissed.
                on_end()

        self._playback = playback
        threading.Thread(target=run, daemon=True).start()

    def play_now(self) -> None:
        """The viewer does not want to wait until the film can play through."""
        if self._playback:
            self._playback.is_impatient = True

    def stop(self) -> None:
        playback, self._playback = self._playback, None
        if playback:
            playback.stop()

    def close(self) -> None:
        self.stop()
        self.buffer.close()
        self.server.close()


class _PlaybackError(Exception):
    def __init__(self, problem: PlayError) -> None:
        super().__init__(problem)
        self.problem = problem


class _Playback:
    """One film from the click to the end."""

    def __init__(self, player: Player, video: Video) -> None:
        self._player = player
        self._video = video
        self._line = player.line
        self._mpv: Mpv | None = None
        self._is_stopped = False
        self.is_impatient = False
        self.state = PlayState(video.path, video.name, duration=video.duration)

    def stop(self) -> None:
        self._is_stopped = True
        if self._mpv:
            self._mpv.close()

    def run(self) -> None:
        try:
            self._play(look_up_parts=False)
        except _PlaybackError as error:
            # After a clean-up the parts lie elsewhere, so they are looked up once more.
            if error.problem == PlayError.MOVED and self._video.find_parts:
                self._run_reporting(lambda: self._play(look_up_parts=True))
            else:
                self.state.problem = error.problem

    def _run_reporting(self, function: Callable[[], None]) -> None:
        try:
            function()
        except _PlaybackError as error:
            self.state.problem = error.problem

    def _play(self, *, look_up_parts: bool) -> None:
        video, buffer = self._video, self._player.buffer
        stream = None
        try:
            if video.file or not video.find_parts:
                url = video.file
            else:
                parts = video.find_parts(look_up_parts)
                stream = buffer.open_stream(video.key, self._player.repository, parts)
                url = self._player.server.url_of(video.key)
                self._wait_until_playable(stream, url)
            if self._is_stopped:
                return
            self.state.phase = Phase.OPENING
            mpv = self._open_window(url, stream)
            if mpv and stream:
                self._follow_stream(mpv, stream)
            while mpv and not self._is_stopped and mpv.is_running():
                time.sleep(_LOOK_EVERY)
                self._note_position(mpv)
        except _PlaybackError:
            raise
        except Exception as error:  # noqa: BLE001 - every other one is shown as not playable
            self._report_failure(error)
        finally:
            if self._mpv:
                self._mpv.close()
            if stream:
                buffer.release(video.key)

    def _report_failure(self, error: Exception) -> None:
        mpv = self._mpv
        if mpv and self.state.phase != Phase.OPENING:
            mpv.wait(2)  # The pipe closes a moment before the program does.
            if not mpv.is_running():
                return  # The film is over, or its window was closed.
        if self._is_stopped:
            return
        self._player.note(f"play: {type(error).__name__} {str(error)[:80]}")
        if isinstance(error, MissingError):
            raise _PlaybackError(PlayError.MOVED) from error
        if isinstance(error, DamagedError):
            raise _PlaybackError(PlayError.DAMAGED) from error
        is_offline = isinstance(error, OSError) and not mpv
        problem = PlayError.OFFLINE if is_offline else PlayError.NOT_PLAYABLE
        raise _PlaybackError(problem) from error

    @staticmethod
    def _raise_problem_of(stream: Stream) -> None:
        if stream.problem:
            is_moved = stream.problem == Problem.MOVED
            raise _PlaybackError(PlayError.MOVED if is_moved else PlayError.DAMAGED)

    # ---------------------------------------------------------------- before it starts

    def _lacking_bytes(self, stream: Stream, first: int, seconds: float) -> float:
        """What must still arrive before the rest of the film plays through."""
        speed = self._line.bytes_per_second
        return max(0, stream.missing_bytes(first) - 0.9 * speed * seconds) if speed else 0

    def _wait_until_playable(self, stream: Stream, url: str) -> None:
        state, line = self.state, self._line
        stream.position = 0
        stream.bytes_ahead = 4 * MB
        started = time.time()
        if not state.duration:
            state.duration = self._player.probe.read_info(url).duration
            stream.position = 0
        size = stream.map.size
        rate = size / state.duration if state.duration else 0
        may_be_too_fast = rate > (0.5 * line.bytes_per_second or _UNKNOWN_LINE)
        first_bytes = min(size, 3 * rate if may_be_too_fast else MB)
        if may_be_too_fast:
            stream.bytes_ahead = size
        while not self._is_stopped:
            self._raise_problem_of(stream)
            speed, ready = line.bytes_per_second, stream.playable_bytes(0)
            is_complete = not stream.missing_bytes(0)
            is_line_known = not may_be_too_fast or is_complete or line.measured_at > started + 5
            lacking = 0.0
            if may_be_too_fast and not is_complete:
                lacking = self._lacking_bytes(stream, 0, state.duration)
            must_wait = is_line_known and lacking > 3 * speed
            state.phase = Phase.WAITING if must_wait else Phase.PREPARING
            state.is_offline = stream.is_offline
            state.bytes_ready, state.bytes_per_second = ready, speed
            state.bytes_needed = ready + max(lacking, first_bytes - ready, 0)
            state.seconds_left = lacking / speed if speed else 0
            if ready >= first_bytes and (self.is_impatient or (is_line_known and lacking <= 0)):
                return
            if lacking and self._player.buffer.make_room() < lacking:
                raise _PlaybackError(PlayError.NO_ROOM)
            time.sleep(_LOOK_EVERY)

    def _open_window(self, url: str, stream: Stream | None) -> Mpv | None:
        ways = [_DIRECT3D, _VULKAN]
        if not self._video.pixels or self._video.pixels > _LARGE_PICTURE:
            ways.reverse()
        for way in ways:
            if self._mpv:
                self._mpv.close()
            try:
                self._mpv = mpv = Mpv(self._player.programs, [*way, *self._player.extra_options])
                mpv.set("force-media-title", self._video.name)
                mpv.command("loadfile", url)
                if self._wait_for_picture(mpv, stream):
                    mpv.set("idle", False)
                    self.state.phase = Phase.PLAYING
                    self.state.duration = self.state.duration or mpv.get("duration") or 0
                    return mpv
            except OSError as error:  # Seen once in a while: the other way is tried.
                self._player.note(f"mpv ended while opening: {error}")
            if self._is_stopped:
                return None
            if stream:
                self._raise_problem_of(stream)
        raise _PlaybackError(PlayError.NOT_PLAYABLE)

    def _wait_for_picture(self, mpv: Mpv, stream: Stream | None) -> bool:
        started = time.time()
        while not self._is_stopped and not (stream and stream.problem):
            if mpv.get("time-pos") is not None:
                return True
            if mpv.get("path") is None and time.time() - started > 2:
                return False  # mpv has given up.
            time.sleep(0.2)
        return False

    # ---------------------------------------------------------------- while it plays

    def _note_position(self, mpv: Mpv) -> float | None:
        position = mpv.get("time-pos")
        if position is not None:
            self.state.position = position
        return position

    def _follow_stream(self, mpv: Mpv, stream: Stream) -> None:
        """Pauses only when the rest could not play through, and says for how long."""
        state, line = self.state, self._line
        rate = stream.map.size / state.duration if state.duration else 0
        # Not earlier, because the table of contents may lie at the end of the file.
        if rate > 0.7 * (line.bytes_per_second or 6 * MB):
            stream.bytes_ahead = stream.map.size
        else:
            stream.bytes_ahead = max(64 * MB, int(150 * rate))
        is_held = wants_no_pause = False
        last_position = 0.0
        while not self._is_stopped and mpv.is_running():
            time.sleep(_LOOK_EVERY)
            self._raise_problem_of(stream)
            position = self._note_position(mpv)
            if position is None or not state.duration:
                continue
            speed, first = line.bytes_per_second, stream.position
            state.bytes_per_second = speed
            # mpv reads far ahead: when it waits, the picture does not have to.
            seconds_in_mpv = mpv.get("demuxer-cache-duration") or 0
            is_dry = stream.seconds_waiting() > 1.2 and seconds_in_mpv < 2.5
            lacking = 0.0
            if is_dry or is_held:
                seconds = max(1, state.duration - position)
                lacking = self._lacking_bytes(stream, first, seconds)
            if abs(position - last_position) > 10:
                wants_no_pause = False
            last_position = position
            if is_held:
                missing = stream.missing_bytes(first)
                is_enough = stream.playable_bytes(first) >= min(3 * MB, missing)
                if not mpv.get("pause"):  # The viewer wants to go on anyway.
                    is_held, wants_no_pause = False, True
                elif lacking <= 0 and (is_enough or not missing):
                    is_held = False
                    mpv.set("pause", False)
                    mpv.show_text(" ", 1)
                else:
                    mpv.show_text(self._explain_pause(lacking, speed), 1500)
            elif lacking > 3 * max(speed, 1) and not wants_no_pause and not mpv.get("pause"):
                is_held = True
                stream.bytes_ahead = stream.map.size
                mpv.set("pause", True)
            elif is_dry:
                mpv.show_text(self._player.texts.loading, 900)
            state.phase = Phase.WAITING if is_held else Phase.PLAYING
            state.seconds_left = lacking / speed if is_held and speed else 0

    def _explain_pause(self, lacking: float, speed: float) -> str:
        texts = self._player.texts
        if not speed:
            return f"{texts.no_connection}\n{texts.skip}"
        minutes, seconds = divmod(int(lacking / speed), 60)
        return f"{texts.waiting} ({minutes}:{seconds:02})\n{texts.skip}"
