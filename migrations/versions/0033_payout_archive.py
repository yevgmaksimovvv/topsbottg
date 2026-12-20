"""Store the archive timestamp separately from the payout lifecycle."""

import sqlalchemy as sa
from alembic import op

revision = "0033_payout_archive"
down_revision = "0032_payout_send_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payouts", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("payouts", "archived_at")
