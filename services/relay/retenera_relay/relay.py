import hashlib
import hmac
import time
from typing import Any, cast

import httpx
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from retenera_core.logging import get_logger
from retenera_core.metrics import (
    OUTBOX_PUBLISHED,
    OUTBOX_UNSENT,
    WEBHOOK_DELIVERIES,
    WEBHOOK_DELIVERIES_FAILED,
    WEBHOOK_DELIVERIES_PENDING,
)
from retenera_core.outbox import (
    WebhookDeliveryRow,
    claim_due_webhook_deliveries,
    claim_unsent,
    count_unsent,
    count_webhook_deliveries,
    enqueue_webhook_delivery,
    mark_sent,
    mark_webhook_delivered,
    mark_webhook_failed,
)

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
        max_webhook_attempts: int = 5,
        webhook_base_backoff_seconds: float = 5.0,
        webhook_max_backoff_seconds: float = 300.0,
        webhook_lease_seconds: float = 30.0,
    ) -> None:
        self.engine = engine
        self.redis = redis_client
        self.batch = batch
        self.doc_ready_webhook_url = doc_ready_webhook_url
        self.hmac_secret = hmac_secret
        self.webhook_timeout_seconds = webhook_timeout_seconds
        self.max_webhook_attempts = max_webhook_attempts
        self.webhook_base_backoff_seconds = webhook_base_backoff_seconds
        self.webhook_max_backoff_seconds = webhook_max_backoff_seconds
        self.webhook_lease_seconds = max(webhook_lease_seconds, webhook_timeout_seconds + 5.0)

    def _send_webhook(self, delivery: WebhookDeliveryRow) -> None:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "x-idempotency-key": delivery.idempotency_key,
        }
        if self.hmac_secret:
            ts = str(int(time.time()))
            headers["x-retenera-timestamp"] = ts
            headers["x-retenera-signature"] = sign_webhook_payload(
                self.hmac_secret, ts, delivery.body
            )
        resp = httpx.post(
            delivery.url,
            content=delivery.body.encode("utf-8"),
            headers=headers,
            timeout=self.webhook_timeout_seconds,
        )
        resp.raise_for_status()

    def deliver_pending_webhooks(self) -> int:
        """Claim each row immediately before its network request.

        Claiming a whole batch would let later rows' leases expire while earlier
        webhook requests are still running. One-row claims keep the lease tied to
        the actual request while the loop remains bounded by self.batch.
        """
        processed = 0
        for _ in range(self.batch):
            with self.engine.begin() as conn:
                due = claim_due_webhook_deliveries(
                    conn, 1, lease_seconds=self.webhook_lease_seconds
                )
            if not due:
                break
            delivery = due[0]
            processed += 1
            try:
                self._send_webhook(delivery)
            except httpx.HTTPError as exc:
                with self.engine.begin() as conn:
                    status = mark_webhook_failed(
                        conn,
                        delivery.id,
                        lease_token=delivery.lease_token,
                        error=str(exc),
                        attempt_count=delivery.attempt_count,
                        max_attempts=delivery.max_attempts,
                        base_backoff_seconds=self.webhook_base_backoff_seconds,
                        max_backoff_seconds=self.webhook_max_backoff_seconds,
                    )
                if status == "stale":
                    log.warning(
                        "webhook_delivery_lease_lost",
                        delivery_id=str(delivery.id),
                        destination=delivery.destination,
                        outcome="failure",
                    )
                    continue
                outcome = "failed" if status == "failed" else "retry"
                WEBHOOK_DELIVERIES.labels(delivery.destination, outcome).inc()
                log.warning(
                    "webhook_delivery_failed",
                    delivery_id=str(delivery.id),
                    destination=delivery.destination,
                    attempt=delivery.attempt_count + 1,
                    max_attempts=delivery.max_attempts,
                    status=status,
                    error=str(exc),
                )
            else:
                with self.engine.begin() as conn:
                    delivered = mark_webhook_delivered(conn, delivery.id, delivery.lease_token)
                if not delivered:
                    log.warning(
                        "webhook_delivery_lease_lost",
                        delivery_id=str(delivery.id),
                        destination=delivery.destination,
                        outcome="success",
                    )
                    continue
                WEBHOOK_DELIVERIES.labels(delivery.destination, "delivered").inc()
                log.info(
                    "webhook_delivery_succeeded",
                    delivery_id=str(delivery.id),
                    destination=delivery.destination,
                )
        return processed

    def publish_batch(self) -> int:
        with self.engine.begin() as conn:
            rows = claim_unsent(conn, self.batch)
            if not rows:
                return 0
            pipe = self.redis.pipeline(transaction=False)
            for row in rows:
                pipe.xadd(row.stream, {"event": row.body})
            # Queue WAITAOF on the same connection as XADD: Redis waits for writes
            # issued by this connection, not arbitrary writes from another client.
            # Allow a full AOF fsync interval plus scheduling/IO headroom under concurrent load.
            # A timeout still fails closed: PostgreSQL leaves the batch retryable.
            cast(Any, pipe).execute_command("WAITAOF", 1, 0, 5000)
            results = pipe.execute()
            # PostgreSQL must not mark an event sent until Redis confirms that
            # the corresponding stream writes have reached its local AOF.
            aof_status = results[-1]
            if (
                not isinstance(aof_status, (list, tuple))
                or not aof_status
                or int(aof_status[0]) < 1
            ):
                raise RedisError(
                    "Redis did not confirm local AOF fsync; outbox batch remains unacknowledged"
                )
            if self.doc_ready_webhook_url:
                for row in rows:
                    if row.event_type == "document.extracted":
                        enqueue_webhook_delivery(
                            conn,
                            event_id=row.id,
                            destination="n8n:doc_ready",
                            url=self.doc_ready_webhook_url,
                            payload_json=row.body,
                            max_attempts=self.max_webhook_attempts,
                        )
            mark_sent(conn, [row.id for row in rows])
        for row in rows:
            OUTBOX_PUBLISHED.labels(row.event_type).inc()
        log.info("outbox_published", count=len(rows))
        if self.doc_ready_webhook_url:
            self.deliver_pending_webhooks()
        return len(rows)

    def run_forever(self, stop: Any, poll_seconds: float = 0.5) -> None:
        last_gauge = 0.0
        while not stop.is_set():
            try:
                published = self.publish_batch()
                delivered = self.deliver_pending_webhooks()
                if time.monotonic() - last_gauge > 5:
                    with self.engine.connect() as conn:
                        OUTBOX_UNSENT.set(count_unsent(conn))
                        WEBHOOK_DELIVERIES_PENDING.set(count_webhook_deliveries(conn, "pending"))
                        WEBHOOK_DELIVERIES_FAILED.set(count_webhook_deliveries(conn, "failed"))
                    last_gauge = time.monotonic()
                if published == 0 and delivered == 0:
                    stop.wait(poll_seconds)
            except (RedisError, SQLAlchemyError, httpx.HTTPError) as exc:
                log.warning("relay_delivery_retry_scheduled", error=str(exc))
                stop.wait(1.0)
