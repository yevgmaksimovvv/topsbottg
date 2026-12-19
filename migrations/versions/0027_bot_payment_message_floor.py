"""Preserve the payment input boundary across FSM transitions."""

import sqlalchemy as sa
from alembic import op

revision = "0027_bot_payment_message_floor"
down_revision = "0026_payment_profile_revision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bot_fsm_states", sa.Column("payment_message_floor", sa.BigInteger(), nullable=True))
    op.add_column("bot_fsm_states", sa.Column("last_payment_update_id", sa.BigInteger(), nullable=True))
    op.add_column(
        "bot_fsm_states", sa.Column("last_payment_update_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_table(
        "bot_payment_callbacks",
        sa.Column(
            "storage_key", sa.String(512),
            sa.ForeignKey("bot_fsm_states.storage_key", ondelete="CASCADE"), primary_key=True,
        ),
        sa.Column("callback_query_id", sa.Text(), primary_key=True),
    )


def downgrade() -> None:
    op.drop_table("bot_payment_callbacks")
    op.drop_column("bot_fsm_states", "last_payment_update_at")
    op.drop_column("bot_fsm_states", "last_payment_update_id")
    op.drop_column("bot_fsm_states", "payment_message_floor")
