from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Connection, text

from retenera_core.events import Event, stream_for
from retenera_core.tracing import current_traceparent


@dataclass(frozen=True)
class OutboxRow:
    id: UUID
    stream: str
    event_type: str
    body: str


@dataclass(frozen=True)
class WebhookDeliveryRow:
    id: UUID
    event_id: UUID
    destination: str
    url: str
    body: str
    idempotency_key: str
    lease_token: UUID
    attempt_count: int
    max_attempts: int


def enqueue(conn: Connection, event: Event) -> None:
    if event.traceparent is None:
        event = event.model_copy(update={"traceparent": current_traceparent()})
    conn.execute(
        text(
            "insert into outbox (id, stream, event_type, payload) "
            "values (:id, :stream, :event_type, cast(:payload as jsonb))"
        ),
        {
            "id": event.id,
            "stream": stream_for(event.type),
            "event_type": event.type,
            "payload": event.model_dump_json(),
        },
    )


def claim_unsent(conn: Connection, limit: int) -> list[OutboxRow]:
    rows = conn.execute(
        text(
            "select id, stream, event_type, cast(payload as text) as body "
            "from outbox where sent_at is null "
            "order by seq limit :limit for update skip locked"
        ),
        {"limit": limit},
    ).all()
    return [OutboxRow(r.id, r.stream, r.event_type, r.body) for r in rows]


def mark_sent(conn: Connection, ids: list[UUID]) -> None:
    if not ids:
        return
    conn.execute(
        text("update outbox set sent_at = now() where id = any(:ids)"),
        {"ids": ids},
    )


def count_unsent(conn: Connection) -> int:
    return int(conn.execute(text("select count(*) from outbox where sent_at is null")).scalar_one())


def enqueue_webhook_delivery(
    conn: Connection,
    *,
    event_id: UUID,
    destination: str,
    url: str,
    payload_json: str,
    max_attempts: int = 5,
) -> None:
    idem_key = f"{event_id}:{destination}"
    conn.execute(
        text(
            "insert into webhook_deliveries "
            "(event_id, destination, url, payload, idempotency_key, max_attempts) "
            "values (:event_id, :destination, :url, cast(:payload as jsonb), :idem, :max_attempts) "
            "on conflict (event_id, destination) do nothing"
        ),
        {
            "event_id": event_id,
            "destination": destination,
            "url": url,
            "payload": payload_json,
            "idem": idem_key,
            "max_attempts": max_attempts,
        },
    )


def claim_due_webhook_deliveries(
    conn: Connection,
    limit: int,
    *,
    lease_seconds: float = 30.0,
) -> list[WebhookDeliveryRow]:
    """Atomically claim due deliveries and issue a fresh ownership token per claim."""
    rows = conn.execute(
        text(
            "with claimable as ("
            "select id from webhook_deliveries "
            "where status = 'pending' and next_attempt_at <= now() "
            "and (lease_expires_at is null or lease_expires_at <= now()) "
            "order by next_attempt_at asc, created_at asc "
            "limit :limit for update skip locked"
            ") "
            "update webhook_deliveries as d "
            "set lease_token = gen_random_uuid(), "
            "lease_expires_at = now() + make_interval(secs => :lease), "
            "updated_at = now() "
            "from claimable c where d.id = c.id "
            "returning d.id, d.event_id, d.destination, d.url, "
            "cast(d.payload as text) as body, d.idempotency_key, "
            "d.lease_token, d.attempt_count, d.max_attempts"
        ),
        {"limit": limit, "lease": lease_seconds},
    ).all()
    return [
        WebhookDeliveryRow(
            id=r.id,
            event_id=r.event_id,
            destination=r.destination,
            url=r.url,
            body=r.body,
            idempotency_key=r.idempotency_key,
            lease_token=r.lease_token,
            attempt_count=int(r.attempt_count),
            max_attempts=int(r.max_attempts),
        )
        for r in rows
    ]


def mark_webhook_delivered(
    conn: Connection, delivery_id: UUID, lease_token: UUID
) -> bool:
    """Complete a webhook only while the caller still owns its unexpired lease."""
    result = conn.execute(
        text(
            "update webhook_deliveries "
            "set status = 'delivered', attempt_count = attempt_count + 1, "
            "delivered_at = now(), last_error = null, lease_token = null, "
            "lease_expires_at = null, updated_at = now() "
            "where id = :id and status = 'pending' and lease_token = :token "
            "and lease_expires_at > now()"
        ),
        {"id": delivery_id, "token": lease_token},
    )
    return result.rowcount == 1


def mark_webhook_failed(
    conn: Connection,
    delivery_id: UUID,
    *,
    lease_token: UUID,
    error: str,
    attempt_count: int,
    max_attempts: int,
    base_backoff_seconds: float = 5.0,
    max_backoff_seconds: float = 300.0,
) -> str:
    """Record failure only if this worker still owns the unexpired delivery lease."""
    new_attempts = attempt_count + 1
    truncated_err = error[:1000]
    if new_attempts >= max_attempts:
        result = conn.execute(
            text(
                "update webhook_deliveries "
                "set status = 'failed', attempt_count = :attempts, "
                "last_error = :err, lease_token = null, lease_expires_at = null, "
                "updated_at = now() "
                "where id = :id and status = 'pending' and lease_token = :token "
                "and lease_expires_at > now()"
            ),
            {
                "id": delivery_id,
                "token": lease_token,
                "attempts": new_attempts,
                "err": truncated_err,
            },
        )
        return "failed" if result.rowcount == 1 else "stale"
    delay = min(max_backoff_seconds, base_backoff_seconds * (2 ** (new_attempts - 1)))
    result = conn.execute(
        text(
            "update webhook_deliveries "
            "set status = 'pending', attempt_count = :attempts, "
            "next_attempt_at = now() + make_interval(secs => :delay), "
            "last_error = :err, lease_token = null, lease_expires_at = null, "
            "updated_at = now() "
            "where id = :id and status = 'pending' and lease_token = :token "
            "and lease_expires_at > now()"
        ),
        {
            "id": delivery_id,
            "token": lease_token,
            "attempts": new_attempts,
            "delay": delay,
            "err": truncated_err,
        },
    )
    return "pending" if result.rowcount == 1 else "stale"

def count_webhook_deliveries(conn: Connection, status: str) -> int:
    return int(
        conn.execute(
            text("select count(*) from webhook_deliveries where status = :status"),
            {"status": status},
        ).scalar_one()
    )
