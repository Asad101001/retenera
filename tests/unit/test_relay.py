from contextlib import contextmanager
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest

from retenera_core.outbox import OutboxRow, WebhookDeliveryRow
from retenera_relay import relay as relay_mod
from retenera_relay.relay import Relay, sign_webhook_payload


class _FakeEngine:
    @contextmanager
    def begin(self):
        yield MagicMock()

    @contextmanager
    def connect(self):
        yield MagicMock()


def test_relay_claims_each_webhook_immediately_before_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deliveries = [
        WebhookDeliveryRow(
            id=uuid4(),
            event_id=uuid4(),
            destination="n8n:doc_ready",
            url="http://n8n:5678/webhook/doc-ready",
            body="{}",
            idempotency_key=f"event-{idx}:n8n:doc_ready",
            lease_token=uuid4(),
            attempt_count=0,
            max_attempts=5,
        )
        for idx in range(3)
    ]
    sequence: list[str] = []
    next_delivery = {"index": 0}

    def _claim_due(conn, limit, *, lease_seconds=30.0):
        assert limit == 1
        sequence.append("claim")
        index = next_delivery["index"]
        if index >= len(deliveries):
            return []
        next_delivery["index"] += 1
        return [deliveries[index]]

    def _mark_delivered(conn, delivery_id, lease_token):
        sequence.append("ack")
        return True

    class _OkResponse:
        def raise_for_status(self) -> None:
            return None

    def _post(url: str, *, content: bytes, headers: dict, timeout: float):
        sequence.append("send")
        return _OkResponse()

    monkeypatch.setattr(relay_mod, "claim_due_webhook_deliveries", _claim_due)
    monkeypatch.setattr(relay_mod, "mark_webhook_delivered", _mark_delivered)
    monkeypatch.setattr(httpx, "post", _post)

    relay = Relay(_FakeEngine(), MagicMock(), batch=3, webhook_timeout_seconds=1.0)
    assert relay.deliver_pending_webhooks() == 3
    assert sequence == ["claim", "send", "ack"] * 3


def test_relay_enqueues_durable_delivery_and_publishes_even_when_webhook_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = OutboxRow(uuid4(), "events.document", "document.extracted", '{"payload":{}}')
    delivery = WebhookDeliveryRow(
        id=uuid4(),
        event_id=row.id,
        destination="n8n:doc_ready",
        url="http://n8n:5678/webhook/doc-ready",
        body=row.body,
        idempotency_key=f"{row.id}:n8n:doc_ready",
        lease_token=uuid4(),
        attempt_count=0,
        max_attempts=5,
    )
    marked_sent: list[list] = []
    enqueued_deliveries: list[dict] = []
    failed_deliveries: list[dict] = []
    claimed_once = {"done": False}

    monkeypatch.setattr(relay_mod, "claim_unsent", lambda conn, batch: [row])
    monkeypatch.setattr(relay_mod, "mark_sent", lambda conn, ids: marked_sent.append(ids))
    monkeypatch.setattr(
        relay_mod,
        "enqueue_webhook_delivery",
        lambda conn, **kwargs: enqueued_deliveries.append(kwargs),
    )

    def _claim_due(conn, limit, *, lease_seconds=30.0):
        if claimed_once["done"]:
            return []
        claimed_once["done"] = True
        return [delivery]

    monkeypatch.setattr(relay_mod, "claim_due_webhook_deliveries", _claim_due)
    monkeypatch.setattr(
        relay_mod,
        "mark_webhook_failed",
        lambda conn, did, **kwargs: failed_deliveries.append({"id": did, **kwargs}) or "pending",
    )

    def _fail_post(*args, **kwargs):
        raise httpx.ConnectError("n8n unreachable")

    monkeypatch.setattr(httpx, "post", _fail_post)

    redis_mock = MagicMock()
    redis_mock.pipeline.return_value.execute.return_value = [b"1-0", [1, 0]]
    r = Relay(
        _FakeEngine(),  # type: ignore[arg-type]
        redis_mock,
        doc_ready_webhook_url="http://n8n:5678/webhook/doc-ready",
        hmac_secret="test-secret",
    )

    published = r.publish_batch()

    assert published == 1
    assert marked_sent == [[row.id]]
    assert len(enqueued_deliveries) == 1
    assert enqueued_deliveries[0]["event_id"] == row.id
    assert len(failed_deliveries) == 1
    assert failed_deliveries[0]["id"] == delivery.id
    redis_mock.pipeline.return_value.execute.assert_called_once()


def test_relay_signs_and_marks_webhook_delivered_after_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = '{"payload":{"document_id":"d1"}}'
    row = OutboxRow(uuid4(), "events.document", "document.extracted", body)
    delivery = WebhookDeliveryRow(
        id=uuid4(),
        event_id=row.id,
        destination="n8n:doc_ready",
        url="http://n8n:5678/webhook/doc-ready",
        body=body,
        idempotency_key=f"{row.id}:n8n:doc_ready",
        lease_token=uuid4(),
        attempt_count=0,
        max_attempts=5,
    )
    marked_sent: list[list] = []
    delivered_ids: list = []
    captured: dict = {}
    claimed_once = {"done": False}

    monkeypatch.setattr(relay_mod, "claim_unsent", lambda conn, batch: [row])
    monkeypatch.setattr(relay_mod, "mark_sent", lambda conn, ids: marked_sent.append(ids))
    monkeypatch.setattr(relay_mod, "enqueue_webhook_delivery", lambda conn, **kwargs: None)

    def _claim_due(conn, limit, *, lease_seconds=30.0):
        if claimed_once["done"]:
            return []
        claimed_once["done"] = True
        return [delivery]

    monkeypatch.setattr(relay_mod, "claim_due_webhook_deliveries", _claim_due)
    monkeypatch.setattr(
        relay_mod,
        "mark_webhook_delivered",
        lambda conn, did, token: delivered_ids.append((did, token)) or True,
    )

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
    redis_mock.pipeline.return_value.execute.return_value = [b"1-0", [1, 0]]
    r = Relay(
        _FakeEngine(),  # type: ignore[arg-type]
        redis_mock,
        doc_ready_webhook_url="http://n8n:5678/webhook/doc-ready",
        hmac_secret="test-secret",
    )

    assert r.publish_batch() == 1
    assert marked_sent == [[row.id]]
    assert delivered_ids == [(delivery.id, delivery.lease_token)]
    assert captured["headers"]["x-idempotency-key"] == delivery.idempotency_key
    ts = captured["headers"]["x-retenera-timestamp"]
    assert captured["headers"]["x-retenera-signature"] == sign_webhook_payload(
        "test-secret", ts, body
    )
