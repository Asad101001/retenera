"""Unit tests for CircuitBreaker."""

from retenera_core.breaker import BreakerState, CircuitBreaker


def test_breaker_starts_closed() -> None:
    b = CircuitBreaker("groq", failure_threshold=3, recovery_timeout=10.0)
    assert b.state == BreakerState.CLOSED
    assert b.allow_request() is True


def test_breaker_opens_after_threshold_and_recovers() -> None:
    b = CircuitBreaker("groq", failure_threshold=2, recovery_timeout=0.0)
    b.record_failure()
    assert b.state == BreakerState.CLOSED
    b.record_failure()
    # recovery_timeout=0.0 transitions immediately to HALF_OPEN on read
    assert b.state == BreakerState.HALF_OPEN
    assert b.allow_request() is True
    b.record_success()
    assert b.state == BreakerState.CLOSED


def test_breaker_stays_open_before_timeout() -> None:
    b = CircuitBreaker("groq", failure_threshold=1, recovery_timeout=60.0)
    b.record_failure()
    assert b.state == BreakerState.OPEN
    assert b.allow_request() is False
