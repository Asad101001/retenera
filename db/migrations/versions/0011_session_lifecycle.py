"""Phase 9B: explicit session-attempt association and full study session lifecycle."""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

UP = [
    "alter table attempts add column if not exists session_id uuid "
    "references study_sessions(id) on delete set null",
    "create index if not exists attempts_session_question "
    "on attempts (session_id, question_id) where session_id is not null",
    "alter table study_sessions add column if not exists started_at timestamptz",
    "alter table study_sessions add column if not exists cancelled_at timestamptz",
    "alter table study_sessions drop constraint if exists study_sessions_status_check",
    "alter table study_sessions add constraint study_sessions_status_check "
    "check (status in ('scheduled', 'in_progress', 'completed', 'abandoned', 'cancelled'))",
]

DOWN = [
    "alter table study_sessions drop constraint if exists study_sessions_status_check",
    "alter table study_sessions add constraint study_sessions_status_check "
    "check (status in ('scheduled', 'completed', 'cancelled'))",
    "alter table study_sessions drop column if exists cancelled_at",
    "alter table study_sessions drop column if exists started_at",
    "drop index if exists attempts_session_question",
    "alter table attempts drop column if exists session_id",
]


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWN:
        op.execute(statement)
