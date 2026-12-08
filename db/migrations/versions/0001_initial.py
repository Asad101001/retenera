from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

UP = [
    "create extension if not exists vector",
    """
    create table users (
        id uuid primary key default gen_random_uuid(),
        email text not null unique,
        created_at timestamptz not null default now()
    )
    """,
    "insert into users (id, email) values "
    "('00000000-0000-0000-0000-000000000001', 'owner@retenera.local')",
    """
    create table documents (
        id uuid primary key default gen_random_uuid(),
        user_id uuid not null references users(id),
        filename text not null,
        content_type text not null,
        content_hash text not null,
        object_key text not null,
        size_bytes bigint not null,
        status text not null default 'UPLOADED'
            check (status in ('UPLOADED', 'EXTRACTED', 'CHUNKED', 'EMBEDDED', 'FAILED')),
        page_count int,
        char_count int,
        text_key text,
        error text,
        attempts int not null default 0,
        created_at timestamptz not null default now(),
        updated_at timestamptz not null default now(),
        unique (user_id, content_hash)
    )
    """,
    "create index documents_user_created on documents (user_id, created_at desc)",
    """
    create table outbox (
        seq bigint generated always as identity primary key,
        id uuid not null unique,
        stream text not null,
        event_type text not null,
        payload jsonb not null,
        created_at timestamptz not null default now(),
        sent_at timestamptz
    )
    """,
    "create index outbox_unsent on outbox (seq) where sent_at is null",
    """
    create table processed_events (
        consumer text not null,
        event_id uuid not null,
        processed_at timestamptz not null default now(),
        primary key (consumer, event_id)
    )
    """,
]

DOWN = [
    "drop table processed_events",
    "drop table outbox",
    "drop table documents",
    "drop table users",
]


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWN:
        op.execute(statement)
