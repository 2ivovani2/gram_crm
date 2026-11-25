"""Add hosted payment checkout and durable webhook hints; keep old financial records."""
from gramly_gateways.schema import tables
from sqlalchemy import MetaData

from alembic import op

revision = '0070_payment_gateways'
down_revision = '0069_inbox_client_priority'
branch_labels = None
depends_on = None

def upgrade():
    op.drop_constraint("ck_payment_provider", "payment", type_="check")
    op.create_check_constraint("ck_payment_provider", "payment", "provider IN ('crypto_pay','telegram_stars','manual','wallet','hosted','cispay','bigpay')")
    op.drop_constraint("ck_subscription_source", "subscription", type_="check")
    op.create_check_constraint("ck_subscription_source", "subscription", "source IN ('free','crypto_pay','telegram_stars','manual','wallet','hosted','cispay','bigpay')")
    for table in tables(MetaData()):
        table.create(op.get_bind())

def downgrade():
    raise RuntimeError("Financial checkout history must not be deleted by downgrade")
