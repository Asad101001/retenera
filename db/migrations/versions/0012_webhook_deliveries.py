"""Stage 4.1: durable outbound webhook delivery tracking and retry schedule."""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

UP = [
    """
    create table if not exists webhook_deliveries (
        id uuid primary key default gen_random_uuid(),
        event_id uuid not null references outbox(id) on delete cascade,
        destination text not null,
        url text not null,
        payload jsonb not null,
        idempotency_key text not null unique,
        status text not null default 'pending'
            check (status in ('pending', 'delivered', 'failed')),
        attempt_count int not null default 0,
        max_attempts int not null default 5,
        next_attempt_at timestamptz not null default now(),
        last_error text,
        delivered_at timestamptz,
        created_at timestamptz not null default now(),
        updated_at timestamptz not null default now(),
        unique (event_id, destination)
    )
    """,
    """
    create index if not exists webhook_deliveries_due
        on webhook_deliveries (next_attempt_at, created_at)
        where status = 'pending'
    """,
    """
    create index if not exists webhook_deliveries_status
        on webhook_deliveries (status, updated_at desc)
    """,
]

DOWN = [
    "drop index if exists webhook_deliveries_status",
    "drop index if exists webhook_deliveries_due",
    "drop table if exists webhook_deliveries",
]


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWN:
        op.execute(statement)
