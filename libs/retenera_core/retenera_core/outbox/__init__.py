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
    rows = conn.execute(
        text(
            "select id, event_id, destination, url, cast(payload as text) as body, "
            "idempotency_key, attempt_count, max_attempts "
            "from webhook_deliveries "
            "where status = 'pending' and next_attempt_at <= now() "
            "order by next_attempt_at asc, created_at asc "
            "limit :limit for update skip locked"
        ),
        {"limit": limit},
    ).all()
    if not rows:
        return []
    ids = [r.id for r in rows]
    conn.execute(
        text(
            "update webhook_deliveries "
            "set next_attempt_at = now() + make_interval(secs => :lease), updated_at = now() "
            "where id = any(:ids)"
        ),
        {"lease": lease_seconds, "ids": ids},
    )
    return [
        WebhookDeliveryRow(
            id=r.id,
            event_id=r.event_id,
            destination=r.destination,
            url=r.url,
            body=r.body,
            idempotency_key=r.idempotency_key,
            attempt_count=int(r.attempt_count),
            max_attempts=int(r.max_attempts),
        )
        for r in rows
    ]


def mark_webhook_delivered(conn: Connection, delivery_id: UUID) -> None:
    conn.execute(
        text(
            "update webhook_deliveries "
            "set status = 'delivered', attempt_count = attempt_count + 1, "
            "delivered_at = now(), last_error = null, updated_at = now() "
            "where id = :id"
        ),
        {"id": delivery_id},
    )


def mark_webhook_failed(
    conn: Connection,
    delivery_id: UUID,
    *,
    error: str,
    attempt_count: int,
    max_attempts: int,
    base_backoff_seconds: float = 5.0,
    max_backoff_seconds: float = 300.0,
) -> str:
    new_attempts = attempt_count + 1
    truncated_err = error[:1000]
    if new_attempts >= max_attempts:
        conn.execute(
            text(
                "update webhook_deliveries "
                "set status = 'failed', attempt_count = :attempts, "
                "last_error = :err, updated_at = now() "
                "where id = :id"
            ),
            {"id": delivery_id, "attempts": new_attempts, "err": truncated_err},
        )
        return "failed"
    delay = min(max_backoff_seconds, base_backoff_seconds * (2 ** (new_attempts - 1)))
    conn.execute(
        text(
            "update webhook_deliveries "
            "set status = 'pending', attempt_count = :attempts, "
            "next_attempt_at = now() + make_interval(secs => :delay), "
            "last_error = :err, updated_at = now() "
            "where id = :id"
        ),
        {"id": delivery_id, "attempts": new_attempts, "delay": delay, "err": truncated_err},
    )
    return "pending"


def count_webhook_deliveries(conn: Connection, status: str) -> int:
    return int(
        conn.execute(
            text("select count(*) from webhook_deliveries where status = :status"),
            {"status": status},
        ).scalar_one()
    )
