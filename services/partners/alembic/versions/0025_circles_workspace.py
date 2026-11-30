"""Prepared reporting slices and concurrent reader indexes; no financial rewrites."""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0025_circles_workspace"
down_revision = "0024_circles_conversion"
branch_labels = depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '250ms'")
    # A concurrent index retry may follow an already committed table creation.
    if not sa.inspect(op.get_bind()).has_table("circles_analytics_slice"):
        op.create_table("circles_analytics_slice",
            sa.Column("interface_bot_id", sa.BigInteger(), primary_key=True),
            sa.Column("is_test", sa.Boolean(), primary_key=True),
            sa.Column("day", sa.Date(), primary_key=True),
            sa.Column("payload", postgresql.JSONB(), nullable=False),
            sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("source_at", sa.DateTime(timezone=True), nullable=False))
    if not sa.inspect(op.get_bind()).has_table("circles_analytics_dirty"):
        op.create_table("circles_analytics_dirty",
            sa.Column("is_test", sa.Boolean(), primary_key=True),
            sa.Column("day", sa.Date(), primary_key=True))
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '250ms'")
        op.execute("SET statement_timeout = '30s'")
        try:
            for name, table, columns in (
                ("circles_order_reporting_created", "circles_order", ["is_test", "created_at", "id"]),
                ("circles_order_reporting_paid", "circles_order", ["is_test", "paid_at", "id"]),
                ("circles_referral_participant_inviter", "circles_referral_participant", ["inviter_id", "joined_at", "customer_id"]),
                ("circles_bot_started", "circles_customer_bot_state", ["interface_bot_id", "started_at", "customer_id"])):
                valid = op.get_bind().execute(sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"), {"name": name}).scalar()
                if valid is False:
                    op.drop_index(name, table_name=table, postgresql_concurrently=True)
                op.create_index(name, table, columns, postgresql_concurrently=True, if_not_exists=True)
        finally:
            op.execute("RESET statement_timeout")
            op.execute("RESET lock_timeout")


def downgrade():
    raise RuntimeError("Keep additive reporting tables; roll back the application instead")
