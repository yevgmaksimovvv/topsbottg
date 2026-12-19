"""Store one-use admin SSE credentials across web slots."""

import sqlalchemy as sa
from alembic import op

revision = "0024_admin_events_credentials"
down_revision = "0023_chat_inbox_start_trust"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "admin_events_credentials",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("telegram_id", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_admin_events_credentials_expires_at", "admin_events_credentials", ["expires_at"],
    )


def downgrade() -> None:
    op.drop_table("admin_events_credentials")
