import hashlib
import hmac
import time
from typing import Any

import httpx
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from retenera_core.logging import get_logger
from retenera_core.metrics import OUTBOX_PUBLISHED, OUTBOX_UNSENT
from retenera_core.outbox import claim_unsent, count_unsent, mark_sent

log = get_logger("retenera.relay")


def sign_webhook_payload(secret: str, timestamp: str, raw_body: str) -> str:
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.{raw_body}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


class Relay:
    def __init__(
        self,
        engine: Engine,
        redis_client: "Redis[str]",
        batch: int = 100,
        *,
        doc_ready_webhook_url: str | None = None,
        hmac_secret: str = "",
        webhook_timeout_seconds: float = 5.0,
    ) -> None:
        self.engine = engine
        self.redis = redis_client
        self.batch = batch
        self.doc_ready_webhook_url = doc_ready_webhook_url
        self.hmac_secret = hmac_secret
        self.webhook_timeout_seconds = webhook_timeout_seconds

    def _dispatch_doc_ready_webhook(self, raw_body: str) -> None:
        if not self.doc_ready_webhook_url:
            return
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.hmac_secret:
            ts = str(int(time.time()))
            headers["x-retenera-timestamp"] = ts
            headers["x-retenera-signature"] = sign_webhook_payload(self.hmac_secret, ts, raw_body)
        resp = httpx.post(
            self.doc_ready_webhook_url,
            content=raw_body.encode("utf-8"),
            headers=headers,
            timeout=self.webhook_timeout_seconds,
        )
        resp.raise_for_status()
        log.info("n8n_doc_ready_webhook_sent", status_code=resp.status_code)

    def publish_batch(self) -> int:
        with self.engine.begin() as conn:
            rows = claim_unsent(conn, self.batch)
            if not rows:
                return 0
            pipe = self.redis.pipeline(transaction=False)
            for row in rows:
                pipe.xadd(row.stream, {"event": row.body})
            pipe.execute()
            mark_sent(conn, [row.id for row in rows])
        for row in rows:
            OUTBOX_PUBLISHED.labels(row.event_type).inc()
        for row in rows:
            if row.event_type == "document.extracted":
                try:
                    self._dispatch_doc_ready_webhook(row.body)
                except httpx.HTTPError as exc:
                    log.warning("n8n_doc_ready_webhook_failed", error=str(exc))
        log.info("outbox_published", count=len(rows))
        return len(rows)

    def run_forever(self, stop: Any, poll_seconds: float = 0.5) -> None:
        last_gauge = 0.0
        while not stop.is_set():
            try:
                published = self.publish_batch()
                if time.monotonic() - last_gauge > 5:
                    with self.engine.connect() as conn:
                        OUTBOX_UNSENT.set(count_unsent(conn))
                    last_gauge = time.monotonic()
                if published == 0:
                    stop.wait(poll_seconds)
            except (RedisError, SQLAlchemyError, httpx.HTTPError) as exc:
                log.warning("relay_delivery_retry_scheduled", error=str(exc))
                stop.wait(1.0)
