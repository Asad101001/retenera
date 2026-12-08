import hashlib
import hmac
import time

import httpx

from retenera_core.events import Event
from retenera_core.logging import get_logger

log = get_logger("retenera.webhooks")


def sign_payload(secret: str, timestamp: str, body: bytes) -> str:
    """Compute hex-encoded HMAC-SHA256 over '<timestamp>.<body>'."""
    message = timestamp.encode("utf-8") + b"." + body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_signature(
    secret: str,
    timestamp: str,
    body: bytes,
    signature: str,
    *,
    max_age_seconds: int = 300,
    now: float | None = None,
) -> bool:
    """Verify an HMAC-SHA256 signature and timestamp freshness."""
    if not secret or not timestamp or not signature:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    current = time.time() if now is None else now
    if abs(current - ts) > max_age_seconds:
        return False
    expected = sign_payload(secret, timestamp, body)
    return hmac.compare_digest(expected, signature.removeprefix("sha256="))


def send_signed_webhook(
    url: str,
    secret: str,
    event: Event,
    *,
    timeout: float = 5.0,
) -> bool:
    """Best-effort HMAC-signed webhook delivery for edge orchestration (n8n)."""
    body = event.model_dump_json().encode("utf-8")
    timestamp = str(int(time.time()))
    headers = {
        "content-type": "application/json",
        "x-correlation-id": event.correlation_id,
        "x-retenera-timestamp": timestamp,
    }
    if secret:
        headers["x-retenera-signature"] = f"sha256={sign_payload(secret, timestamp, body)}"
    try:
        response = httpx.post(url, content=body, headers=headers, timeout=timeout)
        response.raise_for_status()
        return True
    except httpx.HTTPError as exc:
        log.warning(
            "webhook_delivery_failed",
            url=url,
            event_type=event.type,
            event_id=str(event.id),
            error=str(exc),
        )
        return False
