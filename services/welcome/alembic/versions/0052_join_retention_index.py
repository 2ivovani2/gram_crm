"""Index eligible terminal joins without scanning protected or recent history."""

import sqlalchemy as sa

from alembic import op

revision = "0052_join_retention_index"
down_revision = "0051_media_reference_index"
branch_labels = None
depends_on = None

INDEX = "ix_join_request_terminal_retention"
DEFINITION = (
    "join_request(id,(coalesce(processed_at,created_at))) "
    "WHERE status IN ('approved','joined','failed') AND welcome_delivery_id IS NULL "
    "AND error NOT IN ('telegram_temporary_error','internal_error','uncertain','sending_uncertain')"
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        valid = op.get_bind().execute(
            sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"),
            {"name": INDEX},
        ).scalar()
        if valid is False:
            op.execute(f"DROP INDEX CONCURRENTLY {INDEX}")
        op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX} ON {DEFINITION}")
        assert op.get_bind().execute(
            sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"),
            {"name": INDEX},
        ).scalar() is True, "Terminal join retention index is not valid"


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
