"""Apply large channel approval backlogs through bounded owner transactions."""
import sqlalchemy as sa

from alembic import op

revision = "0068_channel_approval_batch"
down_revision = "0067_collected_audience_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '1s'")
    op.execute("SET LOCAL statement_timeout = '5s'")
    op.create_table(
        "channel_approval_batch",
        sa.Column("channel_id", sa.BigInteger(), sa.ForeignKey("channel.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("auto_approve", sa.Boolean(), nullable=False),
        sa.Column("delay_seconds", sa.Integer(), nullable=False),
        sa.Column("cutoff_id", sa.BigInteger(), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("delay_seconds BETWEEN 0 AND 15552000", name="ck_channel_approval_batch_delay"),
        sa.CheckConstraint("cutoff_id >= 0", name="ck_channel_approval_batch_cutoff"),
    )
    op.create_index("ix_channel_approval_batch_requested", "channel_approval_batch", ["requested_at", "channel_id"])


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '1s'")
    op.execute("SET LOCAL statement_timeout = '5s'")
    if op.get_bind().execute(sa.text("SELECT EXISTS(SELECT 1 FROM channel_approval_batch)")).scalar():
        raise RuntimeError("Drain pending channel approval batches before downgrading")
    op.drop_index("ix_channel_approval_batch_requested", table_name="channel_approval_batch")
    op.drop_table("channel_approval_batch")
