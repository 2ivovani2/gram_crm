"""Add Stars quotes and formatting to Circles without changing existing orders."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("circles_author", "circles_clip", "circles_task", "circles_notice_config"):
        op.add_column(table, sa.Column("rich_text", postgresql.JSONB(none_as_null=True)))
    for table in ("circles_author", "circles_clip", "circles_pack"):
        op.add_column(table, sa.Column("stars_price", sa.Integer()))
        op.add_column(table, sa.Column("rub_price_cents", sa.BigInteger()))
        for price in ("stars_price", "rub_price_cents"):
            op.create_check_constraint(f"{table}_{price}_check", table, f"{price} > 0")
    op.drop_constraint("circles_pack_catalog_check", "circles_pack", type_="check")
    op.create_check_constraint("circles_pack_catalog_check", "circles_pack",
        "kind IN ('views','reveals') AND units > 0 AND (price_cents IS NULL OR price_cents > 0) "
        "AND (NOT published OR price_cents IS NOT NULL OR stars_price IS NOT NULL)")
    op.add_column("circles_order", sa.Column("provider", sa.String(24), server_default="crypto_pay", nullable=False))
    op.add_column("circles_order", sa.Column("stars_amount", sa.Integer()))
    op.add_column("circles_order", sa.Column("checkout_query_id", sa.String(128)))
    op.drop_constraint("circles_order_snapshot_check", "circles_order", type_="check")
    op.alter_column("circles_order", "price_cents", existing_type=sa.BigInteger(), nullable=True)
    op.create_check_constraint("circles_order_snapshot_check", "circles_order",
        "units > 0 AND ((provider = 'crypto_pay' AND price_cents IS NOT NULL AND price_cents > 0 AND stars_amount IS NULL) OR "
        "(provider = 'telegram_stars' AND price_cents IS NULL AND stars_amount IS NOT NULL AND stars_amount > 0)) AND ("
        "(kind IN ('views','reveals') AND pack_id IS NOT NULL AND target_id IS NULL AND purchase IS NULL) OR "
        "(kind IN ('clip','author') AND pack_id IS NULL AND target_id IS NOT NULL AND purchase IS NOT NULL))")


def downgrade():
    raise RuntimeError("Preserve paid Stars orders. Roll back invoice creation without downgrading the schema.")
