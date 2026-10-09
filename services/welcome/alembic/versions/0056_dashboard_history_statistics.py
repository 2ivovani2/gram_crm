"""Estimate daily history groups without treating every timestamp as a new day."""

from alembic import op

revision = "0056_history_statistics"
down_revision = "0055_private_subscriptions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL statement_timeout='2s'")
    op.execute("SET LOCAL lock_timeout='1s'")
    op.execute(
        "CREATE STATISTICS IF NOT EXISTS st_flow_delivery_dashboard_daily (ndistinct) "
        "ON (date(timezone('Europe/Minsk',created_at))),status,version_id FROM flow_delivery"
    )
    op.execute("ANALYZE flow_delivery (created_at,status,version_id)")


def downgrade() -> None:
    op.execute("DROP STATISTICS IF EXISTS st_flow_delivery_dashboard_daily")
