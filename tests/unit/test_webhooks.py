from uuid import uuid4

import httpx
import pytest

from retenera_core.events import DocumentExtracted, make_event
from retenera_core.webhooks import send_signed_webhook, sign_payload, verify_signature


def test_sign_and_verify_roundtrip() -> None:
    body = b'{"hello":"world"}'
    sig = sign_payload("top-secret", "1700000000", body)
    assert verify_signature("top-secret", "1700000000", body, sig, now=1700000010)
    assert verify_signature("top-secret", "1700000000", body, f"sha256={sig}", now=1700000010)


def test_verify_rejects_tampering_and_stale_timestamps() -> None:
    body = b'{"hello":"world"}'
    sig = sign_payload("top-secret", "1700000000", body)
    assert not verify_signature("wrong-secret", "1700000000", body, sig, now=1700000010)
    assert not verify_signature("top-secret", "1700000000", b"tampered", sig, now=1700000010)
    assert not verify_signature(
        "top-secret", "1700000000", body, sig, max_age_seconds=60, now=1700000100
    )


def test_send_signed_webhook_degrades_gracefully(monkeypatch: pytest.MonkeyPatch) -> None:
    event = make_event(
        DocumentExtracted(
            document_id=uuid4(),
            page_count=3,
            char_count=120,
            text_key="text/doc.txt",
        ),
        user_id=uuid4(),
    )

    def fail_post(*args: object, **kwargs: object) -> object:
        raise httpx.ConnectError("n8n unreachable")

    monkeypatch.setattr(httpx, "post", fail_post)
    assert send_signed_webhook("http://n8n:5678/webhook/doc-ready", "secret", event) is False
