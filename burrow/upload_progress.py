"""The numbers of a running upload: what was read, what really left, and what was confirmed."""

import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from .engine.engine import Engine

_SECONDS_MEASURED = 45
_SAMPLES_NEEDED = 8


@dataclass(frozen=True)
class _Group:
    """Files are uploaded in groups; the engine only knows what happened since it was opened."""

    bytes_before: int
    size: int
    sent_at_start: int
    verified_at_start: int


class UploadProgress:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self.reset()

    def reset(self) -> None:
        self.total = 0
        self.files = 0
        self.read = 0
        self.sent = 0
        self.verified = 0
        self._group: _Group | None = None
        self._samples: deque[tuple[float, int]] = deque(maxlen=_SECONDS_MEASURED)

    def begin_group(self, bytes_before: int, size: int) -> None:
        self._group = _Group(bytes_before, size, *self._engine.transferred())

    def end_group(self, bytes_done: int) -> None:
        self._group = None
        self.read = self.sent = self.verified = bytes_done

    def sample(self) -> None:
        """Called once a second."""
        group = self._group
        if not group:
            return
        sent, verified = self._engine.transferred()
        self.sent = group.bytes_before + min(group.size, max(0, sent - group.sent_at_start))
        self.verified = group.bytes_before + min(group.size, verified - group.verified_at_start)
        if self.sent:
            self._samples.append((time.time(), self.sent))

    def forget_speed(self) -> None:
        self._samples.clear()

    @property
    def bytes_per_second(self) -> float:
        if len(self._samples) <= _SAMPLES_NEEDED:
            return 0
        (first_time, first), (last_time, last) = self._samples[0], self._samples[-1]
        return max(0, last - first) / max(1, last_time - first_time)

    def to_json(self) -> dict[str, Any] | None:
        if not self.total:
            return None
        stats = self._engine.stats
        return {
            "total": self.total,
            "files": self.files,
            "read": self.read,
            "sent": self.sent,
            "verified": self.verified,
            "bytes_per_second": self.bytes_per_second,
            "pieces": stats.verified_objects,
            "repaired": stats.repaired,
            "obstacle": self._engine.obstacle,
        }
