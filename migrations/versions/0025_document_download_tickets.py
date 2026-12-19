"""Store short-lived single-use document download tickets."""

import sqlalchemy as sa
from alembic import op

revision = "0025_document_download_tickets"
down_revision = "0024_admin_events_credentials"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_download_tickets",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("telegram_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "message_id", sa.Integer(), sa.ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_document_download_tickets_expires_at", "document_download_tickets", ["expires_at"],
    )
    op.create_index(
        "ix_document_download_tickets_message_id", "document_download_tickets", ["message_id"],
    )


def downgrade() -> None:
    op.drop_table("document_download_tickets")
