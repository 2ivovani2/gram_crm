"""Cover collected audience without requiring a personal-start timestamp."""
import sqlalchemy as sa

from alembic import op

revision = "0067_collected_audience_index"
down_revision = "0066_custom_audience_captcha"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout='1s'")
        op.execute("SET statement_timeout='120s'")
        try:
            op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_contact_collected_audience "
                       "ON contact(bot_id,telegram_id) INCLUDE(id,consent_status,consented_at,first_seen_at) "
                       "WHERE delivery_status <> 'dead' "
                       "AND consent_status NOT IN ('unsubscribed','blocked') AND unsubscribed_at IS NULL")
            valid = op.get_bind().execute(sa.text(
                "SELECT indisvalid AND indisready FROM pg_index "
                "WHERE indexrelid=to_regclass('ix_contact_collected_audience')"
            )).scalar_one_or_none()
            if valid is not True:
                raise RuntimeError("Collected-audience index incomplete; migration must not advance")
        finally:
            op.execute("RESET statement_timeout")
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_contact_collected_audience")
