"""Exponential-backoff retry helper with jitter.

Usage::

    from retenera_core.retry import retry_with_backoff

    result = retry_with_backoff(
        my_flaky_function,
        arg1, arg2,
        max_attempts=5,
        base_delay=1.0,
        max_delay=30.0,
        retryable=(httpx.HTTPError, OSError),
    )
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable


class RetryExhausted(Exception):
    """Raised when all retry attempts are exhausted."""

    def __init__(self, attempts: int, last_exc: BaseException) -> None:
        super().__init__(f"Exhausted {attempts} attempts; last error: {last_exc!r}")
        self.attempts = attempts
        self.last_exc = last_exc


def retry_with_backoff[T](
    fn: Callable[..., T],
    *args: object,
    max_attempts: int = 5,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    jitter: float = 0.25,
    retryable: tuple[type[BaseException], ...] = (Exception,),
    **kwargs: object,
) -> T:
    """Call *fn* with *args* / *kwargs*, retrying on *retryable* exceptions.

    Delay between attempts follows truncated binary exponential backoff with
    full jitter: ``delay = random.uniform(0, min(max_delay, base_delay * 2^n))``.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    if base_delay < 0 or max_delay < 0:
        raise ValueError("base_delay and max_delay must be non-negative")
    if jitter < 0:
        raise ValueError("jitter must be non-negative")
    last_exc: BaseException | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fn(*args, **kwargs)
        except retryable as exc:
            last_exc = exc
            if attempt == max_attempts:
                break
            cap = min(max_delay, base_delay * (2 ** (attempt - 1)))
            sleep_for = random.uniform(0, cap) * (1.0 + jitter * random.uniform(-1, 1))
            time.sleep(max(0.0, sleep_for))
    raise RetryExhausted(max_attempts, last_exc)  # type: ignore[arg-type]
