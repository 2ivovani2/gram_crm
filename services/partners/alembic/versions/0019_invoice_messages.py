"""Remember delivered invoice messages for cleanup after verified payment."""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0019_invoice_messages"
down_revision = "0018_payment_gateways"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("circles_order", sa.Column("invoice_message_ids", postgresql.JSONB(), nullable=True))


def downgrade():
    op.drop_column("circles_order", "invoice_message_ids")
