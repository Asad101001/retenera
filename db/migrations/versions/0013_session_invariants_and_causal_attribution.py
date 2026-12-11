"""Stage 4.2 & 4.3: session completion invariants and causal intervention attribution."""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

UP = [
    """
    create unique index if not exists attempts_session_question_uniq
        on attempts (session_id, question_id)
        where session_id is not null
    """,
    """
    create or replace function enforce_study_session_completion()
    returns trigger
    language plpgsql
    as $$
    declare
        total_cnt int;
        answered_cnt int;
    begin
        if new.status = 'completed' then
            select count(*) into total_cnt
            from study_session_items
            where session_id = new.id;

            if total_cnt = 0 then
                raise exception 'study session % cannot be completed with 0 assigned items', new.id
                    using errcode = 'check_violation';
            end if;

            select count(distinct a.question_id) into answered_cnt
            from attempts a
            join study_session_items si
              on si.session_id = a.session_id
             and si.question_id = a.question_id
            where a.session_id = new.id
              and a.user_id = new.user_id;

            if answered_cnt < total_cnt then
                raise exception 'study session % has % of % items answered; cannot complete',
                    new.id, answered_cnt, total_cnt
                    using errcode = 'check_violation';
            end if;

            new.started_at := coalesce(new.started_at, now());
            new.completed_at := coalesce(new.completed_at, now());
        end if;
        return new;
    end;
    $$
    """,
    """
    drop trigger if exists trg_enforce_study_session_completion on study_sessions
    """,
    """
    create trigger trg_enforce_study_session_completion
        before insert or update of status on study_sessions
        for each row
        execute function enforce_study_session_completion()
    """,
    """
    alter table intervention_outcomes
        add column if not exists session_id uuid references study_sessions(id) on delete set null,
        add column if not exists question_id uuid references questions(id) on delete set null,
        add column if not exists attributed_attempt_id uuid references attempts(id) on delete set null,
        add column if not exists attribution_type text,
        add column if not exists delta_mastery real
    """,
    """
    alter table intervention_outcomes
        drop constraint if exists intervention_outcomes_attribution_type_check
    """,
    """
    alter table intervention_outcomes
        add constraint intervention_outcomes_attribution_type_check
        check (
            attribution_type is null or attribution_type in (
                'session_completed',
                'generated_question',
                'concept_review',
                'superseded',
                'expired',
                'session_cancelled'
            )
        )
    """,
    """
    create index if not exists intervention_outcomes_unmeasured_concept
        on intervention_outcomes (user_id, concept_id, created_at desc)
        where measured_at is null
    """,
    """
    create index if not exists intervention_outcomes_session
        on intervention_outcomes (session_id)
        where session_id is not null
    """,
    """
    create index if not exists intervention_outcomes_question
        on intervention_outcomes (question_id)
        where question_id is not null
    """,
]

DOWN = [
    "drop index if exists intervention_outcomes_question",
    "drop index if exists intervention_outcomes_session",
    "drop index if exists intervention_outcomes_unmeasured_concept",
    "alter table intervention_outcomes drop constraint if exists intervention_outcomes_attribution_type_check",
    "alter table intervention_outcomes drop column if exists delta_mastery",
    "alter table intervention_outcomes drop column if exists attribution_type",
    "alter table intervention_outcomes drop column if exists attributed_attempt_id",
    "alter table intervention_outcomes drop column if exists question_id",
    "alter table intervention_outcomes drop column if exists session_id",
    "drop trigger if exists trg_enforce_study_session_completion on study_sessions",
    "drop function if exists enforce_study_session_completion()",
    "drop index if exists attempts_session_question_uniq",
]


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWN:
        op.execute(statement)
