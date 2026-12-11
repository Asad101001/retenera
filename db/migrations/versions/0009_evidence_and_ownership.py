"""Milestone 3: DLQ document state and question grounding provenance."""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

UP = [
    "alter table documents drop constraint if exists documents_status_check",
    "update documents set status = 'FAILED' where status = 'DLQ'",
    "alter table documents add constraint documents_status_check "
    "check (status in ('UPLOADED', 'EXTRACTED', 'CHUNKED', 'EMBEDDED', 'DLQ', 'FAILED'))",
    "alter table questions add column if not exists grounded boolean not null default false",
    "alter table questions add column if not exists grounding_detail text not null default ''",
]

DOWN = [
    "alter table questions drop column if exists grounding_detail",
    "alter table questions drop column if exists grounded",
    "alter table documents drop constraint if exists documents_status_check",
    "update documents set status = 'FAILED' where status = 'DLQ'",
    "alter table documents add constraint documents_status_check "
    "check (status in ('UPLOADED', 'EXTRACTED', 'CHUNKED', 'EMBEDDED', 'FAILED'))",
]


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWN:
        op.execute(statement)
