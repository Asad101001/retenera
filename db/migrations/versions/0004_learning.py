from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

UP = [
    """
    create table attempts (
        id uuid primary key,
        user_id uuid not null references users(id),
        question_id uuid not null references questions(id) on delete cascade,
        grade smallint not null check (grade between 0 and 5),
        latency_ms int check (latency_ms is null or latency_ms >= 0),
        answered_at timestamptz not null default now()
    )
    """,
    "create index attempts_question_time on attempts (question_id, answered_at, id)",
    "create index attempts_user_time on attempts (user_id, answered_at desc)",
    """
    create table question_schedule (
        question_id uuid primary key references questions(id) on delete cascade,
        user_id uuid not null references users(id),
        ease real not null default 2.5,
        interval_days int not null default 0,
        repetitions int not null default 0,
        lapses int not null default 0,
        last_grade smallint,
        last_answered_at timestamptz,
        due_at timestamptz not null,
        updated_at timestamptz not null default now()
    )
    """,
    "create index question_schedule_due on question_schedule (user_id, due_at)",
    """
    create table learner_state (
        user_id uuid not null references users(id),
        concept_id uuid not null references concepts(id) on delete cascade,
        mastery real not null default 0 check (mastery between 0 and 1),
        attempt_count int not null default 0,
        correct_count int not null default 0,
        last_attempt_at timestamptz,
        updated_at timestamptz not null default now(),
        primary key (user_id, concept_id)
    )
    """,
    """
    create table ticks (
        name text not null,
        tick_key text not null,
        executed_at timestamptz not null default now(),
        result jsonb not null default '{}'::jsonb,
        primary key (name, tick_key)
    )
    """,
    """
    create table reminders (
        id uuid primary key default gen_random_uuid(),
        user_id uuid not null references users(id),
        kind text not null,
        bucket_key text not null,
        payload jsonb not null default '{}'::jsonb,
        created_at timestamptz not null default now(),
        delivered_at timestamptz,
        unique (user_id, kind, bucket_key)
    )
    """,
    "create index reminders_pending on reminders (created_at) where delivered_at is null",
    """
    create table mastery_snapshots (
        user_id uuid not null references users(id),
        concept_id uuid not null references concepts(id) on delete cascade,
        day date not null,
        mastery real not null,
        primary key (user_id, concept_id, day)
    )
    """,
]

DOWN = [
    "drop table mastery_snapshots",
    "drop table reminders",
    "drop table ticks",
    "drop table learner_state",
    "drop table question_schedule",
    "drop table attempts",
]


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWN:
        op.execute(statement)
