"""Cover exact audience and weekly activation reads without scanning contact bodies."""
import sqlalchemy as sa

from alembic import op

revision = "0058_dashboard_contact_indexes"
down_revision = "0057_explicit_channels"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout='1s'")
        op.execute("SET statement_timeout='120s'")
        try:
            op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_contact_weekly_dashboard "
                       "ON contact(first_seen_at,bot_id,telegram_id)")
            op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_contact_reachable_dashboard "
                       "ON contact(bot_id,telegram_id) "
                       "INCLUDE(id,consent_status,consented_at,personal_dialog_started_at) "
                       "WHERE bot_started IS TRUE AND personal_dialog_started_at IS NOT NULL "
                       "AND delivery_status <> 'dead' "
                       "AND consent_status NOT IN ('unsubscribed','blocked') "
                       "AND unsubscribed_at IS NULL")
            valid = op.get_bind().execute(sa.text(
                "SELECT count(*) FROM pg_index WHERE indexrelid IN "
                "(to_regclass('ix_contact_weekly_dashboard'),to_regclass('ix_contact_reachable_dashboard')) "
                "AND indisvalid AND indisready"
            )).scalar_one()
            if valid != 2:
                raise RuntimeError("Dashboard indexes incomplete; migration must not advance")
        finally:
            op.execute("RESET statement_timeout")
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_contact_reachable_dashboard")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_contact_weekly_dashboard")
