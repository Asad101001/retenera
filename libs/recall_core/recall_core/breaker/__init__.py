"""Thread-safe circuit breaker (CLOSED -> OPEN -> HALF_OPEN)."""

from __future__ import annotations

import threading
import time
from enum import StrEnum


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpenError(Exception):
    """Raised when a call is rejected because the circuit breaker is open."""


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        recovery_timeout: float = 30.0,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self._lock = threading.Lock()
        self._state = BreakerState.CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._active_timeout = recovery_timeout

    @property
    def state(self) -> BreakerState:
        with self._lock:
            if (
                self._state == BreakerState.OPEN
                and (time.monotonic() - self._opened_at) >= self._active_timeout
            ):
                self._state = BreakerState.HALF_OPEN
                self._active_timeout = self.recovery_timeout
            return self._state

    def allow_request(self) -> bool:
        return self.state != BreakerState.OPEN

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._state = BreakerState.CLOSED
            self._active_timeout = self.recovery_timeout

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._state == BreakerState.HALF_OPEN or self._failures >= self.failure_threshold:
                self._state = BreakerState.OPEN
                self._opened_at = time.monotonic()
                self._active_timeout = self.recovery_timeout

    def trip(self, cooldown: float | None = None) -> None:
        with self._lock:
            self._state = BreakerState.OPEN
            self._opened_at = time.monotonic()
            self._active_timeout = (
                max(0.0, cooldown) if cooldown is not None else self.recovery_timeout
            )
