"""Retain completed broadcast operations across recipient retries."""
from alembic import op

revision = "0053_broadcast_progress"
down_revision = "0052_join_retention_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='1s'")
    op.execute("SET LOCAL statement_timeout='2s'")
    op.execute("ALTER TABLE broadcast_recipient ADD COLUMN completed_operations integer NOT NULL DEFAULT 0")
    op.execute("INSERT INTO feature_flag(key,enabled,config,description) VALUES "
        "('broadcast_operation_progress',false,'{}'::jsonb,'Enable after all delivery workers are upgraded') "
        "ON CONFLICT(key) DO NOTHING")


def downgrade() -> None:
    op.drop_column("broadcast_recipient", "completed_operations")
