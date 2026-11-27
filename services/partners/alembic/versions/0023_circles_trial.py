"""Keep trial delivery separate from permanent ownership."""
import sqlalchemy as sa

from alembic import op

revision = "0023_circles_trial"
down_revision = "0022_checkout_cancellation"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '250ms'")
    op.add_column("circles_clip_access", sa.Column("access_kind", sa.String(16), nullable=False, server_default="permanent"))
    for name in ("trial_outbox_id", "trial_offer_outbox_id"):
        op.add_column("circles_clip_access", sa.Column(name, sa.Integer(), nullable=True))
    op.add_column("circles_clip_access", sa.Column("trial_message_id", sa.BigInteger(), nullable=True))
    for name in ("trial_delivered_at", "trial_expires_at"):
        op.add_column("circles_clip_access", sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    op.add_column("circles_clip_access", sa.Column("trial_restored", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_check_constraint("circles_access_kind", "circles_clip_access", "access_kind IN ('permanent','trial')")
    op.create_index("circles_trial_pending", "circles_clip_access", ["customer_id", "trial_outbox_id"],
                    postgresql_where=sa.text("access_kind = 'trial' AND trial_delivered_at IS NULL AND NOT trial_restored"))
    op.create_table("circles_trial_rank", sa.Column("is_test", sa.Boolean(), primary_key=True),
                    sa.Column("clip_id", sa.Integer(), primary_key=True), sa.Column("author_id", sa.Integer(), nullable=False),
                    sa.Column("category", sa.String(8), nullable=False), sa.Column("sort_order", sa.Integer(), nullable=False),
                    sa.Column("likes", sa.Integer(), nullable=False))
    for suffix, keys in [("top", []), ("author", ["author_id"]), ("category", ["category"])]:
        op.create_index("circles_trial_rank_" + suffix, "circles_trial_rank", ["is_test", *keys, sa.text("likes DESC"), "sort_order", "clip_id"])


def downgrade():
    raise RuntimeError("Keep trial history; disable new trials without returning an incompatible worker")
