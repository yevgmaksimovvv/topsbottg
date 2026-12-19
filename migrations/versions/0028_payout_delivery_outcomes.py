"""Persist payout delivery failures and protect retries during a mixed-version release."""

import sqlalchemy as sa
from alembic import op

revision = "0028_payout_delivery_outcomes"
down_revision = "0027_bot_payment_message_floor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("payout_recipients", sa.Column("failure_code", sa.String(32), nullable=True))
    op.add_column("payout_recipients", sa.Column("retry_not_before", sa.DateTime(timezone=True), nullable=True))

    if op.get_context().dialect.name == "sqlite":
        return

    op.execute(
        """
        CREATE FUNCTION protect_payout_delivery_retry() RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF OLD.status = 'failed' AND NEW.status = 'pending' THEN
                    IF (
                        OLD.failure_code = 'local_error' OR
                        (OLD.failure_code = 'rate_limited'
                         AND OLD.retry_not_before <= clock_timestamp())
                    ) IS NOT TRUE THEN
                        RAISE EXCEPTION 'payout delivery retry is unavailable'
                            USING ERRCODE = 'check_violation';
                    END IF;

                    NEW.failure_code := NULL;
                    NEW.retry_not_before := NULL;
                    NEW.failure_reason := NULL;
                    NEW.failed_at := NULL;
                END IF;
            END IF;

            -- The previous worker writes only the old free-form field.
            IF NEW.status = 'failed' AND NEW.failure_code IS NULL THEN
                NEW.failure_code := 'outcome_unknown';
                NEW.retry_not_before := NULL;
                NEW.failure_reason := 'Исход отправки неизвестен. Проверьте Telegram.';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER protect_payout_delivery_retry
        BEFORE INSERT OR UPDATE OF status, failure_code, failure_reason ON payout_recipients
        FOR EACH ROW EXECUTE FUNCTION protect_payout_delivery_retry()
        """
    )


def downgrade() -> None:
    if op.get_context().dialect.name != "sqlite":
        op.execute("DROP TRIGGER protect_payout_delivery_retry ON payout_recipients")
        op.execute("DROP FUNCTION protect_payout_delivery_retry()")
    op.drop_column("payout_recipients", "retry_not_before")
    op.drop_column("payout_recipients", "failure_code")
