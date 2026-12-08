"""Outcome feedback: strategy_stats tracks measured learning outcomes, not just execution."""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

UP = [
    "alter table strategy_stats add column if not exists measured int not null default 0 "
    "check (measured >= 0)",
    "alter table strategy_stats add column if not exists improved int not null default 0 "
    "check (improved >= 0 and improved <= measured)",
]

DOWN = [
    "alter table strategy_stats drop column if exists improved",
    "alter table strategy_stats drop column if exists measured",
]


def upgrade() -> None:
    for statement in UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWN:
        op.execute(statement)
