"""Add prepared trial quality and durable marketing limits without rewriting history."""
import sqlalchemy as sa

from alembic import op

revision = "0024_circles_conversion"
down_revision = "0023_circles_trial"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '250ms'")
    op.add_column("circles_customer", sa.Column("marketing_reserved_at", sa.DateTime(timezone=True)))
    op.add_column("circles_trial_rank", sa.Column("quality", sa.Numeric(24, 18)))
    op.add_column("circles_trial_rank", sa.Column("reactions", sa.Integer(), nullable=False, server_default="0"))
    for suffix, keys in [("top", []), ("author", ["author_id"]), ("category", ["category"])]:
        op.create_index("circles_trial_quality_" + suffix, "circles_trial_rank",
                        ["is_test", *keys, sa.text("quality DESC NULLS LAST"), sa.text("reactions DESC"), "clip_id"])


def downgrade():
    raise RuntimeError("Keep marketing reservations; disable the conversion flag instead")
