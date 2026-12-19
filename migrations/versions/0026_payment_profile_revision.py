"""Bind payout confirmations to a single revision of payment details."""

import sqlalchemy as sa
from alembic import op

revision = "0026_payment_profile_revision"
down_revision = "0025_document_download_tickets"
branch_labels = None
depends_on = None

_REVISION_DEFAULT = "replace(gen_random_uuid()::text, '-', '')"


def upgrade() -> None:
    op.add_column(
        "payment_profiles",
        sa.Column("details_revision", sa.String(32), server_default=sa.text(_REVISION_DEFAULT), nullable=False),
    )
    # During rollout, older polling instances can still write profiles without supplying a revision.
    op.execute(f"""
        CREATE FUNCTION rotate_payment_profile_revision() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.details_revision = OLD.details_revision
                AND (NEW.raw_payment_details IS DISTINCT FROM OLD.raw_payment_details
                    OR NEW.deleted_at IS DISTINCT FROM OLD.deleted_at) THEN
                NEW.details_revision := {_REVISION_DEFAULT};
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER rotate_payment_profile_revision
        BEFORE UPDATE ON payment_profiles
        FOR EACH ROW EXECUTE FUNCTION rotate_payment_profile_revision();
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER rotate_payment_profile_revision ON payment_profiles")
    op.execute("DROP FUNCTION rotate_payment_profile_revision()")
    op.drop_column("payment_profiles", "details_revision")
