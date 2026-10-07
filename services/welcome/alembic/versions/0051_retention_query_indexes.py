"""Index media references and old left memberships for bounded retention."""

import sqlalchemy as sa

from alembic import op

revision = "0051_media_reference_index"
down_revision = "0050_retention_history"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_delivery_operation_media_gin", "delivery_operation USING gin (media jsonb_path_ops)"),
    ("ix_channel_membership_left_retention", "channel_membership(id,left_at) INCLUDE(contact_id,channel_id) "
     "WHERE status='left' AND left_at IS NOT NULL"),
)


def upgrade() -> None:
    # Interrupted concurrent builds leave invalid indexes; an explicit rerun
    # repairs only this migration's index instead of accepting IF NOT EXISTS.
    with op.get_context().autocommit_block():
        for name, definition in INDEXES:
            valid = op.get_bind().execute(
                sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"),
                {"name": name},
            ).scalar()
            if valid is False:
                op.execute(f"DROP INDEX CONCURRENTLY {name}")
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {definition}")
            assert op.get_bind().execute(
                sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"),
                {"name": name},
            ).scalar() is True, "Retention query index is not valid"


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, _ in reversed(INDEXES):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
