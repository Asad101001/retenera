"""Unit tests for the retry helper."""

import time

import pytest

from retenera_core.retry import RetryExhausted, retry_with_backoff


class TestRetryWithBackoff:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"max_attempts": 0},
            {"base_delay": -1.0},
            {"max_delay": -1.0},
            {"jitter": -1.0},
        ],
    )
    def test_rejects_invalid_retry_configuration(self, kwargs: dict[str, float | int]) -> None:
        with pytest.raises(ValueError):
            retry_with_backoff(lambda: None, **kwargs)  # type: ignore[arg-type]

    def test_success_on_first_attempt(self) -> None:
        called = []

        def fn() -> str:
            called.append(1)
            return "ok"

        result = retry_with_backoff(fn, max_attempts=3, base_delay=0.0)
        assert result == "ok"
        assert len(called) == 1

    def test_retries_until_success(self) -> None:
        attempts = []

        def fn() -> int:
            attempts.append(1)
            if len(attempts) < 3:
                raise OSError("transient")
            return 42

        result = retry_with_backoff(fn, max_attempts=5, base_delay=0.0, retryable=(OSError,))
        assert result == 42
        assert len(attempts) == 3

    def test_raises_retry_exhausted_after_max_attempts(self) -> None:
        def always_fail() -> None:
            raise ValueError("always")

        with pytest.raises(RetryExhausted) as exc_info:
            retry_with_backoff(always_fail, max_attempts=3, base_delay=0.0, retryable=(ValueError,))

        exc = exc_info.value
        assert exc.attempts == 3
        assert isinstance(exc.last_exc, ValueError)

    def test_non_retryable_exception_propagates_immediately(self) -> None:
        called = []

        def fn() -> None:
            called.append(1)
            raise TypeError("not retryable")

        with pytest.raises(TypeError):
            retry_with_backoff(fn, max_attempts=5, base_delay=0.0, retryable=(OSError,))

        assert len(called) == 1

    def test_passes_args_and_kwargs(self) -> None:
        def add(a: int, b: int = 0) -> int:
            return a + b

        assert retry_with_backoff(add, 3, b=4, max_attempts=1) == 7

    def test_zero_base_delay_does_not_sleep_significantly(self) -> None:
        t0 = time.monotonic()
        calls = 0

        def flaky() -> str:
            nonlocal calls
            calls += 1
            if calls < 5:
                raise OSError("boom")
            return "done"

        result = retry_with_backoff(flaky, max_attempts=10, base_delay=0.0, retryable=(OSError,))
        elapsed = time.monotonic() - t0
        assert result == "done"
        assert calls == 5
        assert elapsed < 1.0
