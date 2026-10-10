"""Keep established connections; require explicit permission for new ones."""
import sqlalchemy as sa

from alembic import op

revision = "0057_explicit_channels"
down_revision = "0056_history_statistics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='1s'")
    op.execute("SET LOCAL statement_timeout='2s'")
    op.add_column("channel", sa.Column("connection_enabled", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.execute("UPDATE channel SET connection_enabled=false WHERE NOT is_active")
    op.alter_column("channel", "connection_enabled", server_default=sa.false())
    op.alter_column("channel", "is_active", server_default=sa.false())
    # Old workers cannot activate new chats while the rolling upgrade is in progress.
    op.create_check_constraint("ck_channel_explicit_connection", "channel", "NOT is_active OR connection_enabled")


def downgrade() -> None:
    op.drop_constraint("ck_channel_explicit_connection", "channel", type_="check")
    op.drop_column("channel", "connection_enabled")
    op.alter_column("channel", "is_active", server_default=None)
