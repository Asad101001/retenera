"""Milestone 2: lease fencing, session items, run statuses, and intervention outcomes."""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

UP = [
    "alter table agent_jobs add column if not exists lease_token uuid",
    "alter table agent_runs drop constraint if exists agent_runs_status_check",
    "alter table agent_runs add constraint agent_runs_status_check "
    "check (status in ('created', 'planned', 'awaiting_approval', 'running', "
    "'completed', 'failed', 'partially_failed', 'cancelled'))",
    "alter table study_sessions add column if not exists estimated_minutes int not null default 5",
    "alter table study_sessions add column if not exists completed_at timestamptz",
    """
    create table study_session_items (
        id uuid primary key default gen_random_uuid(),
        session_id uuid not null references study_sessions(id) on delete cascade,
        question_id uuid not null references questions(id) on delete cascade,
        seq int not null,
        unique (session_id, question_id)
    )
    """,
    """
    create table intervention_outcomes (
        id uuid primary key default gen_random_uuid(),
        user_id uuid not null references users(id),
        action_id uuid unique references proposed_actions(id) on delete cascade,
        strategy text not null,
        concept_id uuid references concepts(id) on delete set null,
        mastery_before real not null default 0.0,
        mastery_after real,
        measured_at timestamptz,
        created_at timestamptz not null default now()
    )
    """,
]

DOWN = [
    "drop table if exists intervention_outcomes",
    "drop table if exists study_session_items",
    "alter table study_sessions drop column if exists completed_at",
    "alter table study_sessions drop column if exists estimated_minutes",
    "alter table agent_runs drop constraint if exists agent_runs_status_check",
    "alter table agent_runs add constraint agent_runs_status_check "
    "check (status in ('created', 'planned', 'awaiting_approval', 'completed', "
    "'failed', 'cancelled'))",
    "alter table agent_jobs drop column if exists lease_token",
]


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWN:
        op.execute(statement)
