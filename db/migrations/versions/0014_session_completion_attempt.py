"""Record the exact attempt that transitions a study session to completed."""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        alter table study_sessions
        add column if not exists completed_by_attempt_id uuid
        references attempts(id) on delete set null
        """
    )


def downgrade() -> None:
    op.execute(
        "alter table study_sessions drop column if exists completed_by_attempt_id"
    )
