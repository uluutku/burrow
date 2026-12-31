"""Which videos are left alone, and when a new file is not as good as the old one."""

from dataclasses import replace

import pytest

from burrow.video_rules import VideoFacts, WhyNot, difference, expected_size, read_facts, why_not

_FILM = VideoFacts(
    format="mov,mp4,m4a,3gp,3g2,mj2",
    codec="h264",
    width=1920,
    height=1080,
    seconds=600,
    frames_per_second=30,
    pixels="yuv420p",
    audio=(("aac", 2),),
    audio_bits_per_second=128_000,
    is_interlaced=False,
    is_rotated=False,
    is_hdr=False,
    is_spherical=False,
    has_extra_tracks=False,
)
_BIG = 10**9


def test_ordinary_film_gets_smaller() -> None:
    assert why_not("D:\\films\\a.mp4", _BIG, _FILM) is None
    assert expected_size(_FILM) < _BIG / 4


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"codec": "hevc"}, WhyNot.COMPACT),
        ({"codec": "av1"}, WhyNot.COMPACT),
        ({"codec": "vp9"}, WhyNot.COMPACT),
        ({"codec": "mpeg4"}, WhyNot.OTHER_FORMAT),
        ({"pixels": "yuv444p"}, WhyNot.OTHER_FORMAT),
        ({"is_interlaced": True}, WhyNot.OTHER_FORMAT),
        ({"format": "matroska,webm"}, WhyNot.OTHER_FORMAT),
        ({"is_rotated": True}, WhyNot.ROTATED),
        ({"is_hdr": True}, WhyNot.HDR),
        ({"is_spherical": True}, WhyNot.VR),
        ({"width": 5760, "height": 2880}, WhyNot.VR),
        ({"has_extra_tracks": True}, WhyNot.EXTRA_TRACKS),
        ({"seconds": 0}, WhyNot.UNREADABLE),
    ],
)
def test_unsuitable_films_stay(changes: dict[str, object], reason: WhyNot) -> None:
    assert why_not("D:\\films\\a.mp4", _BIG, replace(_FILM, **changes)) == reason  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("a_180x180_3dh.mp4", WhyNot.VR),
        ("trip VR.mp4", WhyNot.VR),
        ("vrooom.mp4", None),
        ("a.avi", WhyNot.OTHER_FORMAT),
    ],
)
def test_names(name: str, reason: WhyNot | None) -> None:
    assert why_not(f"D:\\films\\{name}", _BIG, _FILM) == reason


def test_film_that_is_small_already_stays() -> None:
    assert why_not("D:\\a.mp4", expected_size(_FILM), _FILM) == WhyNot.LITTLE_SAVING


@pytest.mark.parametrize(
    "changes",
    [{"codec": "h264"}, {"width": 1280}, {"seconds": 590}, {"audio": ()}, {"audio": (("aac", 1),)}],
)
def test_worse_file_is_noticed(changes: dict[str, object]) -> None:
    new = replace(_FILM, codec="av1")
    assert not difference(_FILM, new)
    assert difference(_FILM, replace(new, **changes))  # type: ignore[arg-type]
    assert difference(_FILM, None)


def test_what_ffprobe_says() -> None:
    video = {"codec_type": "video", "codec_name": "h264", "width": 640, "height": 360}
    turned = {**video, "side_data_list": [{"rotation": -90}]}
    subtitle = {"codec_type": "subtitle", "codec_name": "subrip"}
    about = {"format_name": "mp4", "duration": "4.0"}
    facts = read_facts({"streams": [turned, subtitle], "format": about})
    assert facts
    assert facts.is_rotated
    assert facts.has_extra_tracks
    assert read_facts({"streams": [subtitle], "format": about}) is None
    assert read_facts({}) is None
