"""Which videos are worth making smaller, and which ones have to stay as they are."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .paths import name_of

_SMALLEST_SAVING = 0.1

# The new file keeps its name, so its format has to be able to hold AV1. The value is the name
# ffprobe gives the format.
FORMATS = {".mp4": "mp4", ".m4v": "mp4", ".mkv": "matroska"}

_COMPACT_CODECS = ("av1", "hevc", "vp9", "vvc")
_PLAIN_PIXELS = ("yuv420p", "yuvj420p", "yuv420p10le")
_HDR = ("smpte2084", "arib-std-b67")
_VR_NAME = re.compile(
    r"(?<![a-z])(vr|vr180|vr360|180x180|360x180|sbs|3dh|lr_180|tb_360|mkx200|fisheye190)(?![a-z])",
    re.IGNORECASE,
)


class WhyNot(StrEnum):
    """Why a video stays as it is, in words for the user."""

    UNREADABLE = "it could not be read without errors"
    COMPACT = "it is compact already"
    OTHER_FORMAT = "Burrow does not convert its format"
    VR = "VR videos hardly get smaller"
    ROTATED = "it was filmed with a turned camera"
    HDR = "its HDR colours would suffer"
    EXTRA_TRACKS = "it has subtitles or extra tracks that would be lost"
    LITTLE_SAVING = "it would hardly get smaller"


@dataclass(frozen=True)
class VideoFacts:
    """What the rules need to know, and what the new file has to have too."""

    format: str
    codec: str
    width: int
    height: int
    seconds: float
    frames_per_second: float
    pixels: str
    # Codec and number of channels of each sound track.
    audio: tuple[tuple[str, int], ...]
    audio_bits_per_second: int
    is_interlaced: bool
    is_rotated: bool
    is_hdr: bool
    is_spherical: bool
    has_extra_tracks: bool


def read_facts(probed: Mapping[str, Any]) -> VideoFacts | None:
    """Takes the answer of ffprobe apart. None when there is no video in it."""
    streams = probed.get("streams") or ()
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        return None
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    about = probed.get("format", {})
    side_data = video.get("side_data_list") or ()
    return VideoFacts(
        format=about.get("format_name", ""),
        codec=video.get("codec_name", ""),
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        seconds=float(about.get("duration") or 0),
        frames_per_second=_ratio(video.get("avg_frame_rate")) or 30.0,
        pixels=video.get("pix_fmt", ""),
        audio=tuple((s.get("codec_name", ""), int(s.get("channels") or 0)) for s in audio),
        audio_bits_per_second=sum(int(s.get("bit_rate") or 128_000) for s in audio),
        is_interlaced=video.get("field_order", "unknown") not in ("progressive", "unknown"),
        is_rotated=any(item.get("rotation") for item in side_data)
        or video.get("tags", {}).get("rotate", "0") != "0",
        is_hdr=video.get("color_transfer") in _HDR,
        is_spherical=any(
            item.get("side_data_type") in ("Spherical Mapping", "Stereo 3D") for item in side_data
        ),
        has_extra_tracks=any(_would_be_lost(s) for s in streams if s is not video),
    )


def _ratio(text: str | None) -> float:
    above, _, below = (text or "0").partition("/")
    return float(above) / float(below or 1) if float(below or 1) else 0.0


def _would_be_lost(stream: Mapping[str, Any]) -> bool:
    """Sound and the plain subtitles of MP4 files are copied. Chapters look like a track there."""
    kind = stream.get("codec_type")
    is_chapter_list = kind == "data" and stream.get("codec_tag_string") == "text"
    return not (kind == "audio" or stream.get("codec_name") == "mov_text" or is_chapter_list)


def why_not(path: str, size: int, facts: VideoFacts | None) -> WhyNot | None:
    """The reason to leave a video alone, or None if it can be made smaller."""
    if not facts or not facts.width or not facts.height or not facts.seconds:
        return WhyNot.UNREADABLE
    if _is_vr(path, facts):
        return WhyNot.VR
    if facts.codec in _COMPACT_CODECS:
        return WhyNot.COMPACT
    if not _can_be_converted(path, facts):
        return WhyNot.OTHER_FORMAT
    if facts.is_rotated:
        return WhyNot.ROTATED
    if facts.is_hdr:
        return WhyNot.HDR
    if facts.has_extra_tracks:
        return WhyNot.EXTRA_TRACKS
    if saves_too_little(size, expected_size(facts)):
        return WhyNot.LITTLE_SAVING
    return None


def saves_too_little(old_size: int, new_size: int) -> bool:
    return new_size > old_size * (1 - _SMALLEST_SAVING)


def _can_be_converted(path: str, facts: VideoFacts) -> bool:
    format_name = FORMATS.get(extension_of(path))
    return (
        facts.codec == "h264"
        and format_name in facts.format.split(",")
        and facts.pixels in _PLAIN_PIXELS
        and not facts.is_interlaced
    )


def extension_of(path: str) -> str:
    return path[path.rfind(".") :].lower()


def may_be_convertible(path: str) -> bool:
    """What the name alone can tell."""
    return extension_of(path) in FORMATS


def _is_vr(path: str, facts: VideoFacts) -> bool:
    width, height = facts.width, facts.height
    is_wide = width >= 3840 and abs(width / height - 2) < 0.02
    is_square = min(width, height) >= 2880 and abs(width / height - 1) < 0.02
    name = name_of(path.replace("\\", "/"))
    return facts.is_spherical or is_wide or is_square or bool(_VR_NAME.search(name))


def expected_size(facts: VideoFacts) -> int:
    """About how big the new file will be.

    The formula follows a few hundred real conversions: about 2.1 Mbit/s for 1080p at 30 frames,
    1.35 for 720p, 4.8 for 1080p at 60. Single files are often far from it.
    """
    picture = facts.width * facts.height / (1920 * 1080)
    speed = min(max(facts.frames_per_second, 24.0), 120.0) / 30
    video_bits = 2.3e6 * picture**0.75 * speed**0.95
    return int((video_bits + facts.audio_bits_per_second) * facts.seconds / 8)


def difference(old: VideoFacts, new: VideoFacts | None) -> str:
    """What is wrong with a new file, for the log. Empty when it may take the place of the old."""
    if not new:
        return "not readable"
    if new.codec != "av1":
        return f"codec {new.codec}"
    if (new.width, new.height) != (old.width, old.height):
        return f"{new.width}x{new.height} instead of {old.width}x{old.height}"
    if abs(new.seconds - old.seconds) > max(2.0, old.seconds * 0.005):
        return f"{new.seconds:.1f} s instead of {old.seconds:.1f} s"
    if new.audio != old.audio:
        return "other sound tracks"
    return ""
