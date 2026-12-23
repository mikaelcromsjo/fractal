# app/services/ratelimit.py
"""Tiny in-memory sliding-window rate limiter (per process; resets on restart).
Good enough to stop a script hammering the signup form; not a security boundary."""
import time
from collections import deque
from typing import Callable, Deque, Dict


class SlidingWindowLimiter:
    def __init__(self, limit: int, window_seconds: float, clock: Callable[[], float] = time.monotonic):
        self.limit = limit
        self.window = window_seconds
        self.clock = clock  # injectable for tests
        self._hits: Dict[str, Deque[float]] = {}

    def allow(self, key: str) -> bool:
        """Record one attempt for `key`; False when it is over the limit
        (a refused attempt is not counted)."""
        now = self.clock()
        self._forget_old(now)
        hits = self._hits.setdefault(key, deque())
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True

    def blocked(self, key: str) -> bool:
        """True if `key` is already at its limit (does not record anything). Pair with record()
        to count only the failures, e.g. wrong links."""
        now = self.clock()
        hits = self._hits.get(key)
        if not hits:
            return False
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        return len(hits) >= self.limit

    def record(self, key: str) -> None:
        """Count one event for `key` without checking the limit."""
        now = self.clock()
        self._forget_old(now)
        self._hits.setdefault(key, deque()).append(now)

    def reset(self) -> None:
        self._hits.clear()

    def _forget_old(self, now: float) -> None:
        """Keep memory bounded: drop idle keys once the table gets big."""
        if len(self._hits) < 5000:
            return
        for key in [k for k, h in self._hits.items() if not h or h[-1] <= now - self.window]:
            del self._hits[key]
