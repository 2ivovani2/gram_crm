"""Bounded dashboard snapshots and idempotent View analysis receipts."""

from alembic import op

revision = "0048_dashboards"
down_revision = "0047_advertising"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE view_analysis_request (
        update_id BIGINT PRIMARY KEY, owner_id BIGINT NOT NULL REFERENCES owner(id) ON DELETE CASCADE,
        accepted_at TIMESTAMPTZ NOT NULL, completed_at TIMESTAMPTZ,
        kind VARCHAR(16) NOT NULL CHECK (kind IN ('channel','network')),
        target_count INTEGER NOT NULL CHECK (target_count BETWEEN 1 AND 20),
        status VARCHAR(16) NOT NULL CHECK (status IN ('processing','completed','partial','failed')),
        attempt VARCHAR(32) NOT NULL, attempt_number INTEGER NOT NULL DEFAULT 1, successful_count INTEGER NOT NULL DEFAULT 0,
        failed_count INTEGER NOT NULL DEFAULT 0)""")
    op.execute(
        "CREATE INDEX ix_view_analysis_request_accepted ON view_analysis_request(accepted_at,kind,status)"
    )
    op.execute("""CREATE TABLE dashboard_snapshot (
        key VARCHAR(64) PRIMARY KEY, payload JSONB NOT NULL,
        collected_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
    op.execute("INSERT INTO dashboard_snapshot(key,payload) VALUES ('view:tracking','{}'::jsonb)")
    with op.get_context().autocommit_block():
        for name, table, columns in (
            ("ix_flow_delivery_dashboard_created", "flow_delivery", "created_at,status"),
            ("ix_owner_service_dashboard_first", "owner_service_activity", "service,first_seen_at"),
            ("ix_owner_service_dashboard_last", "owner_service_activity", "service,last_seen_at"),
            ("ix_contact_personal_dashboard", "contact", "personal_dialog_started_at,bot_id,telegram_id"),
            ("ix_ad_impression_dashboard_selected", "ad_impression", "selected_at,status"),
            ("ix_ad_impression_dashboard_shown", "ad_impression", "shown_at"),
        ):
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table}({columns})")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name in (
            "ix_flow_delivery_dashboard_created",
            "ix_owner_service_dashboard_first",
            "ix_owner_service_dashboard_last",
            "ix_contact_personal_dashboard",
            "ix_ad_impression_dashboard_selected",
            "ix_ad_impression_dashboard_shown",
        ):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
    op.execute("DROP TABLE view_analysis_request, dashboard_snapshot")
