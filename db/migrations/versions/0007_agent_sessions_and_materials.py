"""Phase 6B hardening: study_sessions, material_requests, job run_after, quiz idempotency."""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

UP = [
    """
    create table study_sessions (
        id uuid primary key default gen_random_uuid(),
        user_id uuid not null references users(id),
        run_id uuid references agent_runs(id) on delete set null,
        action_id uuid unique references proposed_actions(id) on delete set null,
        concept_id uuid not null references concepts(id) on delete cascade,
        due_questions int not null default 0,
        scheduled_for timestamptz not null default now(),
        status text not null default 'scheduled'
            check (status in ('scheduled', 'completed', 'cancelled')),
        created_at timestamptz not null default now()
    )
    """,
    "create index study_sessions_user_time on study_sessions (user_id, scheduled_for)",
    """
    create table material_requests (
        id uuid primary key default gen_random_uuid(),
        user_id uuid not null references users(id),
        run_id uuid references agent_runs(id) on delete set null,
        action_id uuid unique references proposed_actions(id) on delete set null,
        topic text not null,
        reason text not null default '',
        status text not null default 'open'
            check (status in ('open', 'fulfilled', 'dismissed')),
        created_at timestamptz not null default now()
    )
    """,
    "create index material_requests_user_status on material_requests (user_id, status)",
    "alter table questions add column if not exists idempotency_key text",
    "create unique index if not exists questions_user_idem "
    "on questions (user_id, idempotency_key) where idempotency_key is not null",
    "alter table agent_jobs add column if not exists run_after timestamptz not null default now()",
]

DOWN = [
    "alter table agent_jobs drop column if exists run_after",
    "drop index if exists questions_user_idem",
    "alter table questions drop column if exists idempotency_key",
    "drop table material_requests",
    "drop table study_sessions",
]


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWN:
        op.execute(statement)
