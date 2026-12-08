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
