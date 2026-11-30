"""Unit tests for LLMGateway fallback and deferral queue."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from recall_core.breaker import CircuitBreaker
from recall_core.llm import DEFERRAL_STREAM, LLMGateway, LLMResponse, LLMUnavailableError


class _StubProvider:
    def __init__(self, name: str, *, fail: bool = False, content: str = "ok") -> None:
        self.name = name
        self.fail = fail
        self.content = content
        self.calls = 0

    def generate(self, prompt: str, *, system: str = "", max_tokens: int = 1024) -> LLMResponse:
        self.calls += 1
        if self.fail:
            raise RuntimeError(f"{self.name} error")
        return LLMResponse(provider=self.name, model="stub", content=self.content)


def test_gateway_falls_back_to_secondary_on_primary_failure() -> None:
    primary = _StubProvider("groq", fail=True)
    secondary = _StubProvider("gemini", fail=False, content="from gemini")
    gw = LLMGateway([primary, secondary])

    resp = gw.generate("hello")
    assert resp.provider == "gemini"
    assert resp.content == "from gemini"
    assert primary.calls == 1
    assert secondary.calls == 1


def test_gateway_skips_open_breaker_and_defers_when_all_fail() -> None:
    primary = _StubProvider("groq", fail=True)
    secondary = _StubProvider("gemini", fail=True)
    breakers = {
        "groq": CircuitBreaker("groq", failure_threshold=1, recovery_timeout=60.0),
        "gemini": CircuitBreaker("gemini", failure_threshold=1, recovery_timeout=60.0),
    }
    breakers["groq"].record_failure()  # open groq upfront
    redis = MagicMock()
    gw = LLMGateway([primary, secondary], breakers=breakers, redis=redis)

    with pytest.raises(LLMUnavailableError):
        gw.generate("hello", defer_context={"document_id": "doc-1"})

    assert primary.calls == 0  # skipped because breaker was open
    assert secondary.calls == 1
    redis.xadd.assert_called_once()
    assert redis.xadd.call_args.args[0] == DEFERRAL_STREAM
