"""Store the immutable receipt for the first keyed payout send."""

import sqlalchemy as sa
from alembic import op

revision = "0032_payout_send_receipts"
down_revision = "0031_chat_outcome_uncertain"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payout_send_receipts",
        sa.Column("payout_id", sa.Integer(), sa.ForeignKey("payouts.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("actor_telegram_id", sa.BigInteger(), nullable=False),
        sa.Column("key_digest", sa.String(64), nullable=False),
        sa.Column("payload_digest", sa.String(64), nullable=False),
        sa.Column("recipient_count", sa.Integer(), nullable=False),
        sa.CheckConstraint("recipient_count > 0", name="ck_payout_send_receipts_count"),
    )


def downgrade() -> None:
    op.drop_table("payout_send_receipts")
