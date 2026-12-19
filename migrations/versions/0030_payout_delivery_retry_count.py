"""Track the number of manual retries queued for an individual recipient."""

import sqlalchemy as sa
from alembic import op

revision = "0030_payout_delivery_retry_count"
down_revision = "0029_payout_create_idempotency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "payout_recipients",
        sa.Column("delivery_retry_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.execute("""
        UPDATE payout_recipients
        SET delivery_retry_count = retries.count
        FROM (
            SELECT entity_id, count(*) AS count
            FROM audit_log
            WHERE action = 'retry_failed_recipient' AND entity_type = 'payout_recipient'
            GROUP BY entity_id
        ) AS retries
        WHERE CAST(payout_recipients.id AS TEXT) = retries.entity_id
    """)
    if op.get_context().dialect.name == "sqlite":
        return

    # Count the same transition when the previous API is still serving requests.
    op.execute("""
        CREATE FUNCTION count_payout_delivery_retry() RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            NEW.delivery_retry_count := OLD.delivery_retry_count + 1;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER count_payout_delivery_retry
        BEFORE UPDATE OF status ON payout_recipients
        FOR EACH ROW
        WHEN (OLD.status = 'failed' AND NEW.status = 'pending')
        EXECUTE FUNCTION count_payout_delivery_retry();
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "sqlite":
        op.execute("DROP TRIGGER count_payout_delivery_retry ON payout_recipients")
        op.execute("DROP FUNCTION count_payout_delivery_retry()")
    op.drop_column("payout_recipients", "delivery_retry_count")
