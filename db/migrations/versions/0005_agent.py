"""Phase 6 agent persistence: runs, candidates, approvals and audit trail."""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

UP = [
    """
    create table agent_runs (
        id uuid primary key default gen_random_uuid(),
        user_id uuid not null references users(id),
        mode text not null check (mode in ('proactive', 'conversational')),
        status text not null default 'created'
            check (status in ('created', 'planned', 'awaiting_approval', 'completed',
                              'failed', 'cancelled')),
        input jsonb not null default '{}'::jsonb,
        observation jsonb not null default '{}'::jsonb,
        plan jsonb not null default '[]'::jsonb,
        rationale text not null default '',
        idempotency_key text not null,
        error text,
        started_at timestamptz not null default now(),
        finished_at timestamptz,
        unique (user_id, idempotency_key)
    )
    """,
    "create index agent_runs_user_time on agent_runs (user_id, started_at desc)",
    """
    create table proposed_actions (
        id uuid primary key default gen_random_uuid(),
        run_id uuid not null references agent_runs(id) on delete cascade,
        user_id uuid not null references users(id),
        candidate_key text not null,
        action_type text not null,
        payload jsonb not null default '{}'::jsonb,
        tier smallint not null check (tier in (0, 1, 2)),
        priority real not null default 0,
        status text not null default 'proposed'
            check (status in ('proposed', 'approved', 'rejected', 'executed', 'expired')),
        idempotency_key text not null,
        decision_at timestamptz,
        executed_at timestamptz,
        created_at timestamptz not null default now(),
        unique (run_id, candidate_key),
        unique (user_id, idempotency_key)
    )
    """,
    "create index proposed_actions_pending on proposed_actions (user_id, created_at) "
    "where status = 'proposed'",
    """
    create table agent_steps (
        id bigserial primary key,
        run_id uuid not null references agent_runs(id) on delete cascade,
        step_no int not null,
        node text not null,
        status text not null,
        input jsonb not null default '{}'::jsonb,
        output jsonb not null default '{}'::jsonb,
        created_at timestamptz not null default now(),
        unique (run_id, step_no)
    )
    """,
    """
    create table audit_log (
        id bigserial primary key,
        user_id uuid not null references users(id),
        run_id uuid references agent_runs(id) on delete set null,
        action_id uuid references proposed_actions(id) on delete set null,
        actor text not null,
        action text not null,
        detail jsonb not null default '{}'::jsonb,
        created_at timestamptz not null default now()
    )
    """,
    """
    create table strategy_stats (
        user_id uuid not null references users(id),
        strategy text not null,
        trials int not null default 0 check (trials >= 0),
        successes int not null default 0 check (successes >= 0 and successes <= trials),
        updated_at timestamptz not null default now(),
        primary key (user_id, strategy)
    )
    """,
]

DOWN = [
    "drop table strategy_stats",
    "drop table audit_log",
    "drop table agent_steps",
    "drop table proposed_actions",
    "drop table agent_runs",
]


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWN:
        op.execute(statement)
