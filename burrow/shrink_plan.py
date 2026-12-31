"""Looks at videos before they are made smaller: which ones, and how much that may save."""

import os
import stat
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from . import windows
from .encoder import Encoder
from .paths import is_video
from .video_rules import WhyNot, expected_size, why_not

type Fingerprint = tuple[int, int]
"""Size and time of a file. If either is different later, the file is not touched."""

_PROBES_AT_ONCE = 4
_NOT_REALLY_HERE = (
    stat.FILE_ATTRIBUTE_REPARSE_POINT
    | stat.FILE_ATTRIBUTE_OFFLINE
    | 0x00040000  # FILE_ATTRIBUTE_RECALL_ON_OPEN
    | 0x00400000  # FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)


def fingerprint(file: str) -> Fingerprint:
    here = os.lstat(file)
    return here.st_size, here.st_mtime_ns


def is_really_here(here: os.stat_result) -> bool:
    """False for links, and for files that a cloud service only shows."""
    return not here.st_file_attributes & _NOT_REALLY_HERE


def is_own_file(file: str) -> bool:
    """A real file on a disk of this computer, with no other name anywhere.

    Network drives are never written to, and replacing a link would not free any room.
    """
    here = os.lstat(file)
    resolved = os.path.normcase(os.path.realpath(file)) == os.path.normcase(file)
    is_plain = stat.S_ISREG(here.st_mode) and is_really_here(here) and here.st_nlink <= 1
    return windows.is_fixed_drive(file) and resolved and is_plain


@dataclass
class ShrinkPlan:
    videos: dict[str, Fingerprint] = field(default_factory=dict)
    # What each of them may need afterwards.
    expected: dict[str, int] = field(default_factory=dict)
    left_alone: Counter[WhyNot] = field(default_factory=Counter)

    @property
    def size(self) -> int:
        return sum(size for size, _ in self.videos.values())

    def to_json(self) -> dict[str, Any]:
        return {
            "count": len(self.videos),
            "size": self.size,
            "size_after": sum(self.expected.values()),
            "left_alone": [{"reason": r, "count": n} for r, n in self.left_alone.most_common()],
        }


def plan_shrinking(
    files: Iterable[str],
    encoder: Encoder,
    incompressible: Mapping[str, int],
    should_stop: Callable[[], bool] = lambda: False,
) -> ShrinkPlan:
    """Reads only the headers of the files."""
    plan = ShrinkPlan()

    def look_at(file: str) -> tuple[str, Fingerprint, WhyNot | None, int] | None:
        if should_stop():
            return None
        try:
            now = fingerprint(file)
            facts = encoder.read_facts(file) if is_own_file(file) else None
        except OSError:
            return None
        if incompressible.get(file) == now[0]:
            return file, now, WhyNot.LITTLE_SAVING, 0
        return file, now, why_not(file, now[0], facts), expected_size(facts) if facts else 0

    with ThreadPoolExecutor(_PROBES_AT_ONCE) as pool:
        for seen in filter(None, pool.map(look_at, filter(is_video, files))):
            file, now, reason, expected = seen
            if reason:
                plan.left_alone[reason] += 1
            else:
                plan.videos[file], plan.expected[file] = now, expected
    return plan
