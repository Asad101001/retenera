"""Phase 6B: agent_jobs execution queue and concept_edges evidence/confidence."""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

UP = [
    "alter table concept_edges add column if not exists evidence_chunk_id uuid "
    "references chunks(id) on delete set null",
    "alter table concept_edges add column if not exists confidence real not null default 0.5",
    """
    create table agent_jobs (
        id uuid primary key default gen_random_uuid(),
        action_id uuid not null unique references proposed_actions(id) on delete cascade,
        run_id uuid not null references agent_runs(id) on delete cascade,
        user_id uuid not null references users(id),
        action_type text not null,
        payload jsonb not null default '{}'::jsonb,
        status text not null default 'queued'
            check (status in ('queued', 'running', 'completed', 'failed')),
        attempts int not null default 0 check (attempts >= 0),
        max_attempts int not null default 3 check (max_attempts >= 1),
        lease_owner text,
        lease_expires_at timestamptz,
        last_error text,
        result jsonb,
        created_at timestamptz not null default now(),
        updated_at timestamptz not null default now()
    )
    """,
    "create index agent_jobs_claimable on agent_jobs (created_at) "
    "where status in ('queued', 'running')",
]

DOWN = [
    "drop table agent_jobs",
    "alter table concept_edges drop column if exists confidence",
    "alter table concept_edges drop column if exists evidence_chunk_id",
]


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWN:
        op.execute(statement)
