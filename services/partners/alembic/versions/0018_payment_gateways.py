"""Add hosted payment checkout and durable webhook hints; keep old financial records."""
import sqlalchemy as sa
from gramly_gateways.schema import tables
from sqlalchemy import MetaData

from alembic import op

revision = '0018_payment_gateways'
down_revision = '0017'
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("circles_order", sa.Column("gateway_amount", sa.BigInteger()))
    op.add_column("circles_order", sa.Column("gateway_currency", sa.String(3)))
    op.add_column("circles_order", sa.Column("gateway_method", sa.String(16)))
    op.drop_constraint("circles_pack_catalog_check", "circles_pack", type_="check")
    op.create_check_constraint("circles_pack_catalog_check", "circles_pack",
        "kind IN ('views','reveals') AND units > 0 AND (price_cents IS NULL OR price_cents > 0) "
        "AND (NOT published OR price_cents IS NOT NULL OR stars_price IS NOT NULL OR rub_price_cents IS NOT NULL)")
    op.drop_constraint("circles_order_snapshot_check", "circles_order", type_="check")
    op.create_check_constraint("circles_order_snapshot_check", "circles_order",
        "units > 0 AND ((provider = 'crypto_pay' AND price_cents IS NOT NULL AND price_cents > 0 AND stars_amount IS NULL) "
        "OR (provider = 'telegram_stars' AND price_cents IS NULL AND stars_amount IS NOT NULL AND stars_amount > 0) "
        "OR (provider = 'hosted' AND price_cents IS NULL AND stars_amount IS NULL AND gateway_amount IS NOT NULL AND gateway_currency IS NOT NULL AND gateway_method IS NOT NULL AND gateway_amount > 0 "
        "AND gateway_currency IN ('RUB','USD') AND gateway_method IN ('sbp','card','stripe','cashcrypto'))) AND ("
        "(kind IN ('views','reveals') AND pack_id IS NOT NULL AND target_id IS NULL AND purchase IS NULL) OR "
        "(kind IN ('clip','author') AND pack_id IS NULL AND target_id IS NOT NULL AND purchase IS NOT NULL))")
    op.drop_constraint("circles_order_is_test_provider_invoice_id_key", "circles_order", type_="unique")
    op.create_unique_constraint("uq_circles_order_provider_invoice", "circles_order", ["is_test", "provider", "provider_invoice_id"])
    for table in ["circles_analytics_finance", "circles_analytics_finance_total"]:
        op.add_column(table, sa.Column("rub_cents", sa.BigInteger(), nullable=False, server_default="0"))
    for name, kind in [("method", sa.String(16)), ("currency", sa.String(3)), ("merchant_currency", sa.String(3)),
                       ("charged_amount", sa.BigInteger()), ("merchant_amount", sa.BigInteger())]:
        op.add_column("circles_analytics_finance", sa.Column(name, kind))
    op.add_column("circles_analytics_finance", sa.Column("invoice_created", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("circles_analytics_finance", sa.Column("payment_status", sa.String(24)))
    op.add_column("circles_analytics_finance", sa.Column("confirmed_at", sa.DateTime(timezone=True)))
    for table in tables(MetaData()):
        table.create(op.get_bind())

def downgrade():
    raise RuntimeError("Financial checkout history must not be deleted by downgrade")
