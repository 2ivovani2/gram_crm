"""Close a checkout without discarding its financial reconciliation."""
import sqlalchemy as sa

from alembic import op

revision = "0022_checkout_cancellation"
down_revision = "0021_circles_referrals"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '250ms'")
    op.add_column("circles_order", sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    raise RuntimeError("Keep checkout cancellation history; roll back application images instead")
