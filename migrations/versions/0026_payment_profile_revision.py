"""Bind payout confirmations to a single revision of payment details."""

import sqlalchemy as sa
from alembic import op

revision = "0026_payment_profile_revision"
down_revision = "0025_document_download_tickets"
branch_labels = None
depends_on = None

_POSTGRES_REVISION_DEFAULT = "replace(gen_random_uuid()::text, '-', '')"
_SQLITE_REVISION_DEFAULT = "lower(hex(randomblob(16)))"


def _upgrade_sqlite() -> None:
    # SQLite requires a table rebuild to add a nonconstant default.
    op.add_column("payment_profiles", sa.Column("details_revision", sa.String(32), nullable=True))
    op.execute(f"UPDATE payment_profiles SET details_revision = {_SQLITE_REVISION_DEFAULT}")
    with op.batch_alter_table("payment_profiles") as batch:
        batch.alter_column(
            "details_revision",
            existing_type=sa.String(32),
            nullable=False,
            server_default=sa.text(f"({_SQLITE_REVISION_DEFAULT})"),
        )
    op.execute(f"""
        CREATE TRIGGER rotate_payment_profile_revision
        AFTER UPDATE OF raw_payment_details, deleted_at ON payment_profiles
        FOR EACH ROW
        WHEN NEW.details_revision = OLD.details_revision
             AND (NEW.raw_payment_details IS NOT OLD.raw_payment_details OR NEW.deleted_at IS NOT OLD.deleted_at)
        BEGIN
            UPDATE payment_profiles SET details_revision = {_SQLITE_REVISION_DEFAULT} WHERE id = NEW.id;
        END;
    """)


def upgrade() -> None:
    if op.get_context().dialect.name == "sqlite":
        _upgrade_sqlite()
        return

    op.add_column(
        "payment_profiles",
        sa.Column(
            "details_revision", sa.String(32), server_default=sa.text(_POSTGRES_REVISION_DEFAULT), nullable=False,
        ),
    )
    # During rollout, older polling instances can still write profiles without supplying a revision.
    op.execute(f"""
        CREATE FUNCTION rotate_payment_profile_revision() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.details_revision = OLD.details_revision
                AND (NEW.raw_payment_details IS DISTINCT FROM OLD.raw_payment_details
                    OR NEW.deleted_at IS DISTINCT FROM OLD.deleted_at) THEN
                NEW.details_revision := {_POSTGRES_REVISION_DEFAULT};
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
    if op.get_context().dialect.name == "sqlite":
        op.execute("DROP TRIGGER rotate_payment_profile_revision")
        with op.batch_alter_table("payment_profiles") as batch:
            batch.drop_column("details_revision")
        return

    op.execute("DROP TRIGGER rotate_payment_profile_revision ON payment_profiles")
    op.execute("DROP FUNCTION rotate_payment_profile_revision()")
    op.drop_column("payment_profiles", "details_revision")
