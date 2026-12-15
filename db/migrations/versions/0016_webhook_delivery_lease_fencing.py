"""Fence webhook delivery completion to the active relay claim."""

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "alter table webhook_deliveries "
        "add column if not exists lease_token uuid"
    )
    op.execute(
        "alter table webhook_deliveries "
        "add column if not exists lease_expires_at timestamptz"
    )
    op.execute(
        "alter table webhook_deliveries "
        "drop constraint if exists webhook_deliveries_lease_pair_check"
    )
    op.execute(
        "alter table webhook_deliveries "
        "add constraint webhook_deliveries_lease_pair_check "
        "check ((lease_token is null) = (lease_expires_at is null))"
    )


def downgrade() -> None:
    op.execute(
        "alter table webhook_deliveries "
        "drop constraint if exists webhook_deliveries_lease_pair_check"
    )
    op.execute(
        "alter table webhook_deliveries drop column if exists lease_expires_at"
    )
    op.execute(
        "alter table webhook_deliveries drop column if exists lease_token"
    )
