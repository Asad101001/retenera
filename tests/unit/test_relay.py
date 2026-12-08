from contextlib import contextmanager
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest

from retenera_core.outbox import OutboxRow
from retenera_relay import relay as relay_mod
from retenera_relay.relay import Relay, sign_webhook_payload


class _FakeEngine:
    @contextmanager
    def begin(self):
        yield MagicMock()

    @contextmanager
    def connect(self):
        yield MagicMock()


def test_relay_marks_sent_and_publishes_even_when_webhook_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = OutboxRow(uuid4(), "events.document", "document.extracted", '{"payload":{}}')
    marked: list[list] = []

    monkeypatch.setattr(relay_mod, "claim_unsent", lambda conn, batch: [row])
    monkeypatch.setattr(relay_mod, "mark_sent", lambda conn, ids: marked.append(ids))

    def _fail_post(*args, **kwargs):
        raise httpx.ConnectError("n8n unreachable")

    monkeypatch.setattr(httpx, "post", _fail_post)

    redis_mock = MagicMock()
    r = Relay(
        _FakeEngine(),  # type: ignore[arg-type]
        redis_mock,
        doc_ready_webhook_url="http://n8n:5678/webhook/doc-ready",
        hmac_secret="test-secret",
    )

    published = r.publish_batch()

    assert published == 1
    assert marked == [[row.id]]
    redis_mock.pipeline.return_value.execute.assert_called_once()
    redis_mock.pipeline.assert_not_called()


def test_relay_signs_and_marks_sent_after_webhook_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    body = '{"payload":{"document_id":"d1"}}'
    row = OutboxRow(uuid4(), "events.document", "document.extracted", body)
    marked: list[list] = []
    captured: dict = {}

    monkeypatch.setattr(relay_mod, "claim_unsent", lambda conn, batch: [row])
    monkeypatch.setattr(relay_mod, "mark_sent", lambda conn, ids: marked.append(ids))

    class _OkResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

    def _ok_post(url: str, *, content: bytes, headers: dict, timeout: float):
        captured["url"] = url
        captured["content"] = content
        captured["headers"] = headers
        return _OkResponse()

    monkeypatch.setattr(httpx, "post", _ok_post)

    redis_mock = MagicMock()
    r = Relay(
        _FakeEngine(),  # type: ignore[arg-type]
        redis_mock,
        doc_ready_webhook_url="http://n8n:5678/webhook/doc-ready",
        hmac_secret="test-secret",
    )

    assert r.publish_batch() == 1
    assert marked == [[row.id]]
    ts = captured["headers"]["x-retenera-timestamp"]
    assert captured["headers"]["x-retenera-signature"] == sign_webhook_payload(
        "test-secret", ts, body
    )
