"""Preserve an unknown chat delivery outcome across later attempts."""

import sqlalchemy as sa
from alembic import op

revision = "0030_chat_outcome_uncertain"
down_revision = "0029_payout_create_idempotency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chat_message_outbox",
        sa.Column("outcome_uncertain", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("chat_message_outbox", "outcome_uncertain")
