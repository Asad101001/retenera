"""Track the event stage that placed a document in the DLQ.

This is required to replay upload, extraction, and embedding events without
allowing a stale event to resume a different stage.
"""

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "alter table documents add column if not exists dlq_event_type text"
    )
    op.execute(
        "alter table documents drop constraint if exists documents_dlq_event_type_check"
    )
    op.execute(
        "alter table documents add constraint documents_dlq_event_type_check "
        "check (dlq_event_type is null or dlq_event_type in "
        "('document.uploaded', 'document.extracted', 'document.chunked'))"
    )


def downgrade() -> None:
    op.execute(
        "alter table documents drop constraint if exists documents_dlq_event_type_check"
    )
    op.execute("alter table documents drop column if exists dlq_event_type")
