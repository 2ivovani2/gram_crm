"""Cover period-filtered welcome histories without reading delivery rows."""

from alembic import op

revision = "0049_dashboard_indexes"
down_revision = "0048_dashboards"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_flow_delivery_dashboard_version_created ON flow_delivery(version_id,created_at) INCLUDE (status)")
        op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_flow_delivery_dashboard_completed_bot ON flow_delivery(bot_id,version_id,channel_id) WHERE status='completed'")
    # Only the small routing catalog; never sample message/media contents.
    op.execute("ANALYZE content_flow (id,kind,is_active,bot_id)")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_flow_delivery_dashboard_version_created")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_flow_delivery_dashboard_completed_bot")
