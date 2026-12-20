"""Store the archive timestamp separately from the payout lifecycle."""

import sqlalchemy as sa
from alembic import op

revision = "0033_payout_archive"
down_revision = "0032_payout_send_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("payouts") as batch:
        batch.add_column(sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_check_constraint(
            "ck_payouts_archive_final_visible",
            "archived_at IS NULL OR (deleted_at IS NULL AND status IN ('completed', 'cancelled'))",
        )


def downgrade() -> None:
    with op.batch_alter_table("payouts") as batch:
        batch.drop_constraint("ck_payouts_archive_final_visible", type_="check")
        batch.drop_column("archived_at")
