"""Keep transport identity while preserving shared Circles balances and entitlements."""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0020_interface_transport"
down_revision = "0019_invoice_messages"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("partners_inbox_event", "partners_outbox", "circles_customer", "circles_order", "circles_random_spin"):
        op.add_column(table, sa.Column("interface_bot_id", sa.BigInteger(), nullable=True))
    op.create_table("circles_customer_bot_state",
        sa.Column("customer_id", sa.BigInteger(), sa.ForeignKey("circles_customer.id"), primary_key=True),
        sa.Column("interface_bot_id", sa.BigInteger(), primary_key=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(), nullable=False))
    op.create_index("partners_interface_pending_order", "partners_inbox_event", ["source_key", "actor_telegram_id", "id"],
        postgresql_where=sa.text("source_key LIKE 'owner:%' AND status IN ('pending','processing')"))
    op.create_index("partners_interface_waiting_start", "partners_outbox", ["interface_bot_id", "chat_id", "id"],
        postgresql_where=sa.text("status = 'waiting_start'"))


def downgrade():
    op.drop_index("partners_interface_waiting_start", table_name="partners_outbox")
    op.drop_index("partners_interface_pending_order", table_name="partners_inbox_event")
    op.drop_table("circles_customer_bot_state")
    for table in ("circles_random_spin", "circles_order", "circles_customer", "partners_outbox", "partners_inbox_event"):
        op.drop_column(table, "interface_bot_id")
