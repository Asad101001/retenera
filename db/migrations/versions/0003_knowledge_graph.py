"""Phase 4 - concepts, concept_edges, and questions tables."""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

UP = [
    """
    create table concepts (
        id uuid primary key default gen_random_uuid(),
        user_id uuid not null references users(id),
        name text not null,
        summary text not null default '',
        source_document_id uuid references documents(id) on delete set null,
        source_chunk_id uuid references chunks(id) on delete set null,
        created_at timestamptz not null default now(),
        unique (user_id, name)
    )
    """,
    """
    create table concept_edges (
        id uuid primary key default gen_random_uuid(),
        user_id uuid not null references users(id),
        from_concept_id uuid not null references concepts(id) on delete cascade,
        to_concept_id uuid not null references concepts(id) on delete cascade,
        relation text not null check (relation in ('prerequisite', 'related', 'part_of')),
        weight real not null default 1.0,
        created_at timestamptz not null default now(),
        unique (from_concept_id, to_concept_id, relation)
    )
    """,
    """
    create table questions (
        id uuid primary key default gen_random_uuid(),
        user_id uuid not null references users(id),
        concept_id uuid not null references concepts(id) on delete cascade,
        chunk_id uuid references chunks(id) on delete set null,
        prompt text not null,
        answer text not null,
        difficulty int not null default 3 check (difficulty between 1 and 5),
        created_at timestamptz not null default now()
    )
    """,
    "create index questions_user_concept on questions (user_id, concept_id)",
]

DOWN = [
    "drop table questions",
    "drop table concept_edges",
    "drop table concepts",
]


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWN:
        op.execute(statement)
