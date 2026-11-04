"""Index repeated-checkout lookup without scanning a bot's historical orders."""
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='2s'")
    op.create_index("partners_buyer_order_lookup", "partners_payment_order",
                    ["instance_id", "buyer_telegram_id", "bundle_id", "publication_version", "is_test", "created_at", "id"])


def downgrade():
    raise RuntimeError("Use a compatible application rollback; preserve the checkout index")
