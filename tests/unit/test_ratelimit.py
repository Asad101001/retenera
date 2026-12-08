"""Unit tests for TokenBucket rate limiter."""

import pytest

from retenera_core.ratelimit import TokenBucket


def test_token_bucket_enforces_capacity() -> None:
    bucket = TokenBucket(rate_per_second=1.0, capacity=2.0)
    assert bucket.try_acquire() is True
    assert bucket.try_acquire() is True
    assert bucket.try_acquire() is False


def test_token_bucket_rejects_non_positive_params() -> None:
    with pytest.raises(ValueError):
        TokenBucket(rate_per_second=0.0, capacity=1.0)
    with pytest.raises(ValueError):
        TokenBucket(rate_per_second=1.0, capacity=0.0)
