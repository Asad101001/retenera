import functools

import httpx
import pytest

import retenera_core.llm as llm


def _patch_client(monkeypatch: pytest.MonkeyPatch, handler: httpx.MockTransport) -> None:
    monkeypatch.setattr(llm.httpx, "Client", functools.partial(httpx.Client, transport=handler))


def test_api_key_travels_in_a_header_not_the_url(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def respond(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["header"] = request.headers.get("x-goog-api-key")
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    _patch_client(monkeypatch, httpx.MockTransport(respond))
    result = llm.GeminiProvider("secret-key").generate("hi")
    assert result.content == "ok"
    assert "secret-key" not in str(seen["url"])
    assert seen["header"] == "secret-key"


def test_errors_do_not_leak_the_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_client(monkeypatch, httpx.MockTransport(lambda request: httpx.Response(500)))
    with pytest.raises(httpx.HTTPStatusError) as caught:
        llm.GeminiProvider("secret-key").generate("hi")
    assert "secret-key" not in str(caught.value)
