"""Keep expired-lease guards independent of the accumulated terminal job history."""
import sqlalchemy as sa

from alembic import op

revision = "0060_delivery_job_lease_guard"
down_revision = "0059_owner_reply_completion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout='1s'")
        op.execute("SET statement_timeout='120s'")
        try:
            op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_delivery_job_processing_lease "
                       "ON delivery_job(lease_expires_at) "
                       "WHERE status='processing' AND lease_expires_at IS NOT NULL")
            valid = op.get_bind().execute(sa.text(
                "SELECT indisvalid AND indisready FROM pg_index "
                "WHERE indexrelid=to_regclass('ix_delivery_job_processing_lease')"
            )).scalar_one()
            if not valid:
                raise RuntimeError("Job lease index incomplete; migration must not advance")
        finally:
            op.execute("RESET statement_timeout")
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_delivery_job_processing_lease")
