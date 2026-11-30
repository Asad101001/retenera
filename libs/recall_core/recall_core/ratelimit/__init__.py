"""Thread-safe token-bucket rate limiter."""

from __future__ import annotations

import threading
import time


class RateLimitExceeded(Exception):
    """Raised when a token bucket cannot satisfy a request immediately."""


class TokenBucket:
    def __init__(self, *, rate_per_second: float, capacity: float) -> None:
        if rate_per_second <= 0 or capacity <= 0:
            raise ValueError("rate_per_second and capacity must be positive")
        self.rate = rate_per_second
        self.capacity = capacity
        self._tokens = capacity
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def try_acquire(self, tokens: float = 1.0) -> bool:
        with self._lock:
            now = time.monotonic()
            elapsed = max(0.0, now - self._last)
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
            self._last = now
            if self._tokens >= tokens:
                self._tokens -= tokens
                return True
            return False
