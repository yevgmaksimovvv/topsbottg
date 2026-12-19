"""Preserve the payment input boundary across FSM transitions."""

import sqlalchemy as sa
from alembic import op

revision = "0027_bot_payment_message_floor"
down_revision = "0026_payment_profile_revision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bot_fsm_states", sa.Column("payment_message_floor", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("bot_fsm_states", "payment_message_floor")
