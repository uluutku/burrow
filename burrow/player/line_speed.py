"""How fast the line is."""

import threading
import time
from collections import deque

_WINDOW_SECONDS = 8
_WARM_UP_SECONDS = 3.5
_ENOUGH_CONNECTIONS = 5


class LineSpeed:
    """Measured only while enough connections are busy.

    Otherwise the number would show how little was asked for, not how much is possible.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._arrived: deque[tuple[float, int]] = deque()
        self._busy_connections = 0
        self._busy_since: float | None = None
        self._speed = 0.0
        self.measured_at = 0.0

    def assume(self, bytes_per_second: float) -> None:
        """Starts with what was measured last time."""
        self._speed = self._speed or bytes_per_second

    def begin(self) -> None:
        self._count_connections(1)

    def end(self) -> None:
        self._count_connections(-1)

    def _count_connections(self, change: int) -> None:
        with self._lock:
            self._busy_connections += change
            if self._busy_connections < _ENOUGH_CONNECTIONS:
                self._busy_since = None
            else:
                self._busy_since = self._busy_since or time.time()

    def add(self, size: int) -> None:
        with self._lock:
            self._arrived.append((time.time(), size))

    @property
    def bytes_per_second(self) -> float:
        """0 as long as it is not known."""
        now = time.time()
        with self._lock:
            while self._arrived and self._arrived[0][0] < now - _WINDOW_SECONDS:
                self._arrived.popleft()
            if self._busy_since and now - self._busy_since > _WARM_UP_SECONDS:
                window = min(_WINDOW_SECONDS, now - self._busy_since)
                arrived = sum(size for when, size in self._arrived if when >= now - window)
                is_same_run = self.measured_at > self._busy_since
                measured = arrived / window
                self._speed = self._speed * 0.8 + measured * 0.2 if is_same_run else measured
                self.measured_at = now
            return self._speed
