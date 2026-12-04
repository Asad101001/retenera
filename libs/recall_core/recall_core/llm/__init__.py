"""Multi-provider LLM gateway: Groq primary -> Gemini fallback -> Redis deferral queue."""

from __future__ import annotations

import json
from typing import Protocol, cast

import httpx
from pydantic import BaseModel
from redis import Redis

from recall_core.breaker import CircuitBreaker, CircuitOpenError
from recall_core.logging import get_logger
from recall_core.ratelimit import RateLimitExceeded, TokenBucket

log = get_logger("recall.llm")

DEFERRAL_STREAM = "deferral.events.llm"


class LLMUnavailableError(Exception):
    """Raised when all LLM providers are unavailable or rate-limited."""


class LLMResponse(BaseModel):
    provider: str
    model: str
    content: str


class LLMProvider(Protocol):
    name: str

    def generate(self, prompt: str, *, system: str = "", max_tokens: int = 1024) -> LLMResponse: ...


class GroqProvider:
    name = "groq"

    def __init__(self, api_key: str, model: str = "llama-3.3-70b-versatile", timeout: float = 30.0):
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def generate(self, prompt: str, *, system: str = "", max_tokens: int = 1024) -> LLMResponse:
        if not self.api_key:
            raise RuntimeError("GROQ_API_KEY not configured")
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={"model": self.model, "messages": messages, "max_tokens": max_tokens},
            )
            resp.raise_for_status()
            data = resp.json()
            text = cast(str, data["choices"][0]["message"]["content"])
            return LLMResponse(provider=self.name, model=self.model, content=text)


class GeminiProvider:
    name = "gemini"

    def __init__(self, api_key: str, model: str = "gemini-2.0-flash", timeout: float = 30.0):
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def generate(self, prompt: str, *, system: str = "", max_tokens: int = 1024) -> LLMResponse:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY not configured")
        full_prompt = f"{system}\n\n{prompt}" if system else prompt
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        )
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(
                url,
                headers={"x-goog-api-key": self.api_key},
                json={
                    "contents": [{"parts": [{"text": full_prompt}]}],
                    "generationConfig": {"maxOutputTokens": max_tokens},
                },
            )
            resp.raise_for_status()
            data = resp.json()
            text = cast(str, data["candidates"][0]["content"]["parts"][0]["text"])
            return LLMResponse(provider=self.name, model=self.model, content=text)


class LLMGateway:
    """Routes LLM calls through primary/fallback providers with circuit breakers & rate limits."""

    def __init__(
        self,
        providers: list[LLMProvider],
        *,
        breakers: dict[str, CircuitBreaker] | None = None,
        buckets: dict[str, TokenBucket] | None = None,
        redis: Redis[str] | None = None,
    ) -> None:
        self.providers = providers
        self.breakers = breakers or {p.name: CircuitBreaker(p.name) for p in providers}
        self.buckets = buckets or {
            p.name: TokenBucket(rate_per_second=0.5, capacity=10.0) for p in providers
        }
        self.redis = redis

    def generate(
        self,
        prompt: str,
        *,
        system: str = "",
        max_tokens: int = 1024,
        defer_context: dict[str, str] | None = None,
    ) -> LLMResponse:
        errors: list[str] = []
        for provider in self.providers:
            breaker = self.breakers[provider.name]
            bucket = self.buckets[provider.name]
            if not breaker.allow_request():
                errors.append(f"{provider.name}: {CircuitOpenError.__name__}")
                continue
            if not bucket.try_acquire(1.0):
                errors.append(f"{provider.name}: {RateLimitExceeded.__name__}")
                continue
            try:
                resp = provider.generate(prompt, system=system, max_tokens=max_tokens)
                breaker.record_success()
                return resp
            except Exception as exc:
                breaker.record_failure()
                errors.append(f"{provider.name}: {exc}")
                log.warning("llm_provider_failed", provider=provider.name, error=str(exc)[:200])

        if self.redis is not None and defer_context is not None:
            self.redis.xadd(
                DEFERRAL_STREAM,
                {"context": json.dumps(defer_context), "errors": "; ".join(errors)[:1000]},
            )
            log.warning("llm_request_deferred", errors="; ".join(errors)[:200])
        raise LLMUnavailableError("; ".join(errors) or "no LLM providers configured")
