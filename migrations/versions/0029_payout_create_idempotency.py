"""Store the creator's request identity on the same row as the payout."""

import sqlalchemy as sa
from alembic import op

revision = "0029_payout_create_idempotency"
down_revision = "0028_payout_delivery_outcomes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("payouts") as batch:
        batch.add_column(sa.Column("create_idempotency_key", sa.String(128), nullable=True))
        batch.add_column(sa.Column("create_payload_digest", sa.String(64), nullable=True))
        batch.create_unique_constraint(
            "uq_payouts_creator_create_key", ["created_by_telegram_id", "create_idempotency_key"]
        )
        batch.create_check_constraint(
            "ck_payouts_create_idempotency_pair",
            "(create_idempotency_key IS NULL) = (create_payload_digest IS NULL)",
        )


def downgrade() -> None:
    with op.batch_alter_table("payouts") as batch:
        batch.drop_constraint("ck_payouts_create_idempotency_pair", type_="check")
        batch.drop_constraint("uq_payouts_creator_create_key", type_="unique")
        batch.drop_column("create_payload_digest")
        batch.drop_column("create_idempotency_key")
