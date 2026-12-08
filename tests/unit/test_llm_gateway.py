"""Unit tests for LLMGateway fallback and deferral queue."""

from __future__ import annotations

from unittest.mock import MagicMock

import httpx
import pytest

from retenera_core.breaker import CircuitBreaker
from retenera_core.llm import (
    DEFERRAL_STREAM,
    GroqProvider,
    LLMGateway,
    LLMResponse,
    LLMUnavailableError,
)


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


def test_groq_provider_retries_429_using_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def fake_post(self: httpx.Client, url: str, **kwargs: object) -> httpx.Response:
        nonlocal calls
        calls += 1
        req = httpx.Request("POST", url)
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0.01"}, request=req)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "[]"}}]},
            request=req,
        )

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    provider = GroqProvider(api_key="test-key", model="openai/gpt-oss-20b", max_retries=2)
    resp = provider.generate("hello")
    assert resp.content == "[]"
    assert calls == 2


def test_gateway_opens_breaker_immediately_on_long_429(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_post(self: httpx.Client, url: str, **kwargs: object) -> httpx.Response:
        req = httpx.Request("POST", url)
        return httpx.Response(429, headers={"Retry-After": "45"}, request=req)

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    provider = GroqProvider(api_key="test-key", model="openai/gpt-oss-20b", max_inline_wait=5.0)
    gw = LLMGateway([provider])
    with pytest.raises(LLMUnavailableError):
        gw.generate("hello")
    assert gw.breakers["groq"].allow_request() is False


def test_groq_gpt_oss_request_reserves_reasoning_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_post(self: httpx.Client, url: str, **kwargs: object) -> httpx.Response:
        seen.update(kwargs["json"])  # type: ignore[call-overload]
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "[]"}}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    GroqProvider(api_key="test-key", model="openai/gpt-oss-20b").generate("hi", max_tokens=800)
    assert seen["reasoning_effort"] == "low"
    assert seen["max_completion_tokens"] == 800 + 1024

    seen.clear()
    GroqProvider(api_key="test-key", model="llama-3.3-70b-versatile").generate("hi", max_tokens=800)
    assert "reasoning_effort" not in seen
    assert seen["max_completion_tokens"] == 800
    assert "max_tokens" not in seen


@pytest.mark.parametrize("message", [{"content": None}, {"content": "  "}, {}])
def test_groq_empty_completion_is_a_provider_failure(
    monkeypatch: pytest.MonkeyPatch, message: dict[str, object]
) -> None:
    def fake_post(self: httpx.Client, url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": message, "finish_reason": "length"}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    gw = LLMGateway([GroqProvider(api_key="test-key", model="openai/gpt-oss-20b")])
    with pytest.raises(LLMUnavailableError, match="empty completion"):
        gw.generate("hello")
