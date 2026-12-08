"""Multi-provider LLM gateway: Groq primary -> Gemini fallback -> Redis deferral queue."""

from __future__ import annotations

import json
import random
import re
import time
from typing import Protocol, cast

import httpx
from pydantic import BaseModel
from redis import Redis

from retenera_core.breaker import CircuitBreaker, CircuitOpenError
from retenera_core.logging import get_logger
from retenera_core.ratelimit import RateLimitExceeded, TokenBucket

log = get_logger("retenera.llm")

DEFERRAL_STREAM = "deferral.events.llm"
_REASONING_HEADROOM_TOKENS = 1024


class LLMUnavailableError(Exception):
    """Raised when all LLM providers are unavailable or rate-limited."""


class LLMRateLimitError(RuntimeError):
    """Raised when an LLM provider returns HTTP 429."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _parse_retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("retry-after")
    if raw:
        try:
            return max(0.0, float(raw.strip()))
        except ValueError:
            pass
    for key in ("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
        val = headers.get(key)
        if not val:
            continue
        total = 0.0
        matched = False
        for num, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", val.strip()):
            matched = True
            v = float(num)
            if unit == "ms":
                total += v / 1000.0
            elif unit == "s":
                total += v
            elif unit == "m":
                total += v * 60.0
            elif unit == "h":
                total += v * 3600.0
        if matched:
            return total
        try:
            return max(0.0, float(val.strip()))
        except ValueError:
            pass
    return None


class LLMResponse(BaseModel):
    provider: str
    model: str
    content: str


class LLMProvider(Protocol):
    name: str

    def generate(self, prompt: str, *, system: str = "", max_tokens: int = 1024) -> LLMResponse: ...


class GroqProvider:
    name = "groq"

    def __init__(
        self,
        api_key: str,
        model: str = "llama-3.3-70b-versatile",
        timeout: float = 30.0,
        max_retries: int = 2,
        max_inline_wait: float = 8.0,
    ):
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.max_retries = max_retries
        self.max_inline_wait = max_inline_wait

    def generate(self, prompt: str, *, system: str = "", max_tokens: int = 1024) -> LLMResponse:
        if not self.api_key:
            raise RuntimeError("GROQ_API_KEY not configured")
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        last_exc: Exception | None = None
        with httpx.Client(timeout=self.timeout) as client:
            for attempt in range(self.max_retries + 1):
                try:
                    resp = client.post(
                        "https://api.groq.com/openai/v1/chat/completions",
                        headers={"Authorization": f"Bearer {self.api_key}"},
                        json=self._request_body(messages, max_tokens),
                    )
                except httpx.TransportError as exc:
                    last_exc = exc
                    if attempt >= self.max_retries:
                        raise
                    time.sleep(
                        min(self.max_inline_wait, 0.5 * (2**attempt) + random.uniform(0, 0.25))
                    )
                    continue

                if resp.status_code == 429:
                    retry_after = _parse_retry_after(resp.headers)
                    err = LLMRateLimitError(
                        f"Groq HTTP 429 rate limited (retry_after={retry_after})",
                        retry_after=retry_after,
                    )
                    if retry_after is not None and retry_after > self.max_inline_wait:
                        raise err
                    if attempt >= self.max_retries:
                        raise err
                    wait = (
                        retry_after
                        if retry_after is not None
                        else min(
                            self.max_inline_wait, (1.5 * (2**attempt)) + random.uniform(0, 0.5)
                        )
                    )
                    time.sleep(max(0.0, min(wait, self.max_inline_wait)))
                    continue

                if resp.status_code >= 500 and attempt < self.max_retries:
                    time.sleep(
                        min(self.max_inline_wait, 0.5 * (2**attempt) + random.uniform(0, 0.25))
                    )
                    continue

                resp.raise_for_status()
                data = resp.json()
                text = data["choices"][0]["message"].get("content")
                if not isinstance(text, str) or not text.strip():
                    finish = data["choices"][0].get("finish_reason")
                    raise RuntimeError(
                        f"Groq returned an empty completion (finish_reason={finish})"
                    )
                return LLMResponse(provider=self.name, model=self.model, content=text)
        raise RuntimeError(f"Groq request failed: {last_exc}")

    def _request_body(self, messages: list[dict[str, str]], max_tokens: int) -> dict[str, object]:
        body: dict[str, object] = {
            "model": self.model,
            "messages": messages,
            "max_completion_tokens": max_tokens,
            "temperature": 0.2,
        }
        if self.model.startswith("openai/gpt-oss"):
            # Reasoning tokens count against max_completion_tokens; without headroom the visible
            # answer comes back empty or truncated.
            body["reasoning_effort"] = "low"
            body["max_completion_tokens"] = max_tokens + _REASONING_HEADROOM_TOKENS
        return body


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
            p.name: TokenBucket(rate_per_second=0.4, capacity=2.0) for p in providers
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
            if not bucket.acquire(1.0, timeout=10.0):
                errors.append(f"{provider.name}: {RateLimitExceeded.__name__}")
                continue
            try:
                resp = provider.generate(prompt, system=system, max_tokens=max_tokens)
                breaker.record_success()
                return resp
            except LLMRateLimitError as exc:
                cooldown = (
                    exc.retry_after if exc.retry_after is not None else breaker.recovery_timeout
                )
                breaker.trip(cooldown)
                errors.append(f"{provider.name}: {exc}")
                log.warning("llm_provider_rate_limited", provider=provider.name, cooldown=cooldown)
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
