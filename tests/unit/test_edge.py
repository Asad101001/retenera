"""Unit tests for Phase 7 edge endpoints and HMAC webhook verification."""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from retenera_api.edge import verify_hmac_signature
from retenera_api.main import create_app
from retenera_core.config import Settings

USER_ID = UUID("00000000-0000-0000-0000-000000000001")


def _client(conn: MagicMock, *, hmac_secret: str = "top-secret") -> TestClient:
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value = conn
    engine.begin.return_value.__exit__.return_value = False
    engine.connect.return_value.__enter__.return_value = conn
    engine.connect.return_value.__exit__.return_value = False
    settings = Settings(default_user_id=USER_ID, n8n_hmac_secret=hmac_secret)
    app = create_app(
        engine=engine,
        redis_client=MagicMock(),
        blobstore=MagicMock(),
        settings=settings,
    )
    app.state.engine = engine
    app.state.blobstore = MagicMock()
    app.state.settings = settings
    app.state.clock = lambda: datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    return TestClient(app)


def test_verify_hmac_signature() -> None:
    body = b'{"event_id":"e1","action":"ping"}'
    sig = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    assert verify_hmac_signature("secret", body, sig) is True
    assert verify_hmac_signature("secret", body, "sha256=wrong") is False
    assert verify_hmac_signature("secret", body, None) is False
    # Empty secret must fail closed unless allow_insecure=True
    assert verify_hmac_signature("", body, None) is False
    assert verify_hmac_signature("", body, None, allow_insecure=True) is True


def test_daily_digest_returns_summary() -> None:
    conn = MagicMock()
    r1, r2, r3, r4 = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    r1.scalar_one.return_value = 5
    r2.mappings.return_value.all.return_value = [{"id": uuid4(), "name": "Outbox", "mastery": 0.35}]
    r3.scalar_one.return_value = 2
    r4.scalar_one.return_value = 3
    conn.execute.side_effect = [r1, r2, r3, r4]

    resp = _client(conn).get("/edge/digest")
    assert resp.status_code == 200
    body = resp.json()
    assert body["due_count"] == 5
    assert body["pending_approvals"] == 2
    assert "Outbox" in body["summary_text"]


def test_signed_webhook_rejects_bad_sig_and_dedups_replay() -> None:
    conn = MagicMock()
    first = MagicMock()
    first.one_or_none.return_value = SimpleNamespace(event_id=uuid4())
    second = MagicMock()
    second.one_or_none.return_value = None
    conn.execute.side_effect = [first, second]

    client = _client(conn, hmac_secret="my-secret")
    payload = b'{"event_id":"evt-1","action":"ping","payload":{}}'
    bad = client.post(
        "/edge/webhooks/n8n",
        content=payload,
        headers={"x-retenera-signature": "sha256=bad", "content-type": "application/json"},
    )
    assert bad.status_code == 401

    good_sig = "sha256=" + hmac.new(b"my-secret", payload, hashlib.sha256).hexdigest()
    r1 = client.post(
        "/edge/webhooks/n8n",
        content=payload,
        headers={"x-retenera-signature": good_sig, "content-type": "application/json"},
    )
    r2 = client.post(
        "/edge/webhooks/n8n",
        content=payload,
        headers={"x-retenera-signature": good_sig, "content-type": "application/json"},
    )
    assert r1.json()["status"] == "accepted"
    assert r2.json()["status"] == "duplicate"
