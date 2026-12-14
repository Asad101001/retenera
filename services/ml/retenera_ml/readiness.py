"""Thread-safe ML model readiness state shared by the service and health checks."""

from __future__ import annotations

import threading


class ModelReadiness:
    """Expose model initialization progress without leaking exception details."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = "not_started"
        self._error: str | None = None

    def mark_loading(self) -> None:
        with self._lock:
            self._state = "loading"
            self._error = None

    def mark_ready(self) -> None:
        with self._lock:
            self._state = "ready"
            self._error = None

    def mark_failed(self, error: BaseException) -> None:
        with self._lock:
            self._state = "failed"
            self._error = type(error).__name__

    def snapshot(self) -> dict[str, str | bool | None]:
        with self._lock:
            return {
                "state": self._state,
                "ready": self._state == "ready",
                "error": self._error,
            }
