"""circles_and_live_payments

Revision ID: 0003
Revises: 0002
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None

def upgrade():
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.create_table('partners_content_calendar',
    sa.Column('name', sa.String(length=32), nullable=False),
    sa.Column('next_boundary_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_instance_id', sa.Integer(), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('name')
    )
    op.create_table('partners_content_notification',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('event_key', sa.String(length=160), nullable=False),
    sa.Column('kind', sa.String(length=48), nullable=False),
    sa.Column('message', sa.Text(), nullable=False),
    sa.Column('details', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('event_key')
    )
    op.create_table('partners_finance_settings',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('stars_usd_rate', sa.Numeric(precision=20, scale=10), nullable=True),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.CheckConstraint('id = 1'),
    sa.CheckConstraint('stars_usd_rate IS NULL OR stars_usd_rate > 0'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('partners_payment_event',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('provider', sa.String(length=32), nullable=False),
    sa.Column('event_key', sa.String(length=128), nullable=False),
    sa.Column('provider_reference', sa.String(length=128), nullable=False),
    sa.Column('payload_ciphertext', sa.Text(), nullable=False),
    sa.Column('status', sa.String(length=24), nullable=False),
    sa.Column('is_test', sa.Boolean(), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('due_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('lease_token', sa.String(length=64), nullable=True),
    sa.Column('last_error_code', sa.String(length=64), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('provider', 'is_test', 'event_key')
    )
    op.create_index('partners_payment_event_claim', 'partners_payment_event', ['status', 'due_at'], unique=False)
    op.create_table('partners_team_member',
    sa.Column('telegram_id', sa.BigInteger(), nullable=False),
    sa.Column('sso_username', sa.String(length=200), nullable=True),
    sa.Column('permissions', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.PrimaryKeyConstraint('telegram_id'),
    sa.UniqueConstraint('sso_username')
    )
    op.create_table('partners_allocation_trigger',
    sa.Column('program_id', sa.Integer(), nullable=False),
    sa.Column('generation', sa.Integer(), nullable=False),
    sa.Column('processed_generation', sa.Integer(), nullable=False),
    sa.Column('due_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['program_id'], ['partners_program.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('program_id')
    )
    op.create_index('partners_allocation_due', 'partners_allocation_trigger', ['due_at'], unique=False, postgresql_where=sa.text('generation > processed_generation'))
    op.create_table('partners_bundle_media',
    sa.Column('catalog_item_id', sa.Integer(), nullable=False),
    sa.Column('media_id', sa.String(length=36), nullable=False),
    sa.Column('position', sa.Integer(), nullable=False),
    sa.CheckConstraint('position >= 0'),
    sa.ForeignKeyConstraint(['catalog_item_id'], ['partners_catalog_item.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['media_id'], ['partners_media.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('catalog_item_id', 'media_id'),
    sa.UniqueConstraint('catalog_item_id', 'position')
    )
    op.create_table('partners_content_cycle',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('instance_id', sa.Integer(), nullable=False),
    sa.Column('cycle_key', sa.String(length=16), nullable=False),
    sa.Column('boundary_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('target', sa.Integer(), nullable=False),
    sa.Column('assigned', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("status IN ('pending','complete','skipped','closed')"),
    sa.CheckConstraint('target BETWEEN 0 AND 15 AND assigned BETWEEN 0 AND target'),
    sa.ForeignKeyConstraint(['instance_id'], ['partners_program_assignment.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('instance_id', 'cycle_key')
    )
    op.create_index('partners_content_cycle_pending', 'partners_content_cycle', ['instance_id', 'boundary_at', 'id'], unique=False, postgresql_where=sa.text("status = 'pending'"))
    op.create_table('partners_content_event',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('event_key', sa.String(length=160), nullable=False),
    sa.Column('kind', sa.String(length=48), nullable=False),
    sa.Column('instance_id', sa.Integer(), nullable=True),
    sa.Column('bundle_id', sa.Integer(), nullable=True),
    sa.Column('details', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['bundle_id'], ['partners_catalog_item.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['instance_id'], ['partners_program_assignment.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('event_key')
    )
    op.create_table('partners_instance_state',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('instance_id', sa.Integer(), nullable=False),
    sa.Column('bot_revision', sa.Integer(), nullable=False),
    sa.Column('state', sa.String(length=24), nullable=False),
    sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("state IN ('connecting','active','paused','error','detaching','detached')"),
    sa.ForeignKeyConstraint(['instance_id'], ['partners_program_assignment.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('instance_id', 'bot_revision', 'state')
    )
    op.create_index('partners_instance_state_asof', 'partners_instance_state', ['instance_id', 'occurred_at', 'id'], unique=False)
    op.create_table('partners_payment_order',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=False),
    sa.Column('bot_id', sa.Integer(), nullable=False),
    sa.Column('instance_id', sa.Integer(), nullable=False),
    sa.Column('program_id', sa.Integer(), nullable=False),
    sa.Column('program_name', sa.String(length=128), nullable=False),
    sa.Column('bundle_id', sa.Integer(), nullable=False),
    sa.Column('publication_version', sa.Integer(), nullable=False),
    sa.Column('bundle_title', sa.String(length=256), nullable=False),
    sa.Column('buyer_telegram_id', sa.BigInteger(), nullable=False),
    sa.Column('buyer_username', sa.String(length=64), nullable=False),
    sa.Column('provider', sa.String(length=32), nullable=False),
    sa.Column('is_test', sa.Boolean(), nullable=False),
    sa.Column('price_cents', sa.BigInteger(), nullable=False),
    sa.Column('owner_share_bps', sa.Integer(), nullable=False),
    sa.Column('original_currency', sa.String(length=8), nullable=False),
    sa.Column('expected_amount', sa.Numeric(precision=28, scale=10), nullable=False),
    sa.Column('valuation_kind', sa.String(length=24), nullable=False),
    sa.Column('rate_snapshot', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('status', sa.String(length=32), nullable=False),
    sa.Column('provider_invoice_id', sa.String(length=128), nullable=True),
    sa.Column('invoice_url', sa.Text(), nullable=True),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('reconcile_offset', sa.Integer(), nullable=False),
    sa.Column('due_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('lease_token', sa.String(length=64), nullable=True),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_error_code', sa.String(length=64), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("provider IN ('telegram_stars','crypto_pay','rub_mock')"),
    sa.CheckConstraint("valuation_kind IN ('actual_usd','stars_estimate','test')"),
    sa.CheckConstraint('owner_share_bps BETWEEN 0 AND 10000'),
    sa.CheckConstraint('price_cents > 0 AND expected_amount > 0'),
    sa.ForeignKeyConstraint(['bot_id'], ['partners_managed_bot.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['bundle_id'], ['partners_catalog_item.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['instance_id'], ['partners_program_assignment.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['owner_id'], ['partners_owner.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['program_id'], ['partners_program.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('provider', 'is_test', 'provider_invoice_id')
    )
    op.create_index(op.f('ix_partners_payment_order_bot_id'), 'partners_payment_order', ['bot_id'], unique=False)
    op.create_index('partners_payment_order_claim', 'partners_payment_order', ['status', 'due_at'], unique=False)
    op.create_table('partners_bundle_assignment',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('instance_id', sa.Integer(), nullable=False),
    sa.Column('bundle_id', sa.Integer(), nullable=False),
    sa.Column('cycle_id', sa.Integer(), nullable=False),
    sa.Column('publication_version', sa.Integer(), nullable=False),
    sa.Column('assigned_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('revoked_reason', sa.String(length=32), nullable=True),
    sa.ForeignKeyConstraint(['bundle_id'], ['partners_catalog_item.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['cycle_id'], ['partners_content_cycle.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['instance_id'], ['partners_program_assignment.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('instance_id', 'bundle_id')
    )
    op.create_index('partners_bundle_assignment_cycle', 'partners_bundle_assignment', ['cycle_id'], unique=False)
    op.create_index('partners_bundle_assignment_uses', 'partners_bundle_assignment', ['bundle_id', 'publication_version'], unique=False, postgresql_where=sa.text('revoked_at IS NULL'))
    op.create_table('partners_payment_receipt',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('order_id', sa.String(length=36), nullable=True),
    sa.Column('provider', sa.String(length=32), nullable=False),
    sa.Column('reference', sa.String(length=128), nullable=False),
    sa.Column('kind', sa.String(length=24), nullable=False),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('reconcile_offset', sa.Integer(), nullable=False),
    sa.Column('last_error_code', sa.String(length=64), nullable=True),
    sa.Column('status', sa.String(length=32), nullable=False),
    sa.Column('bot_id', sa.Integer(), nullable=True),
    sa.Column('buyer_telegram_id', sa.BigInteger(), nullable=True),
    sa.Column('original_currency', sa.String(length=8), nullable=False),
    sa.Column('original_amount', sa.String(length=64), nullable=False),
    sa.Column('payload_ciphertext', sa.Text(), nullable=False),
    sa.Column('is_test', sa.Boolean(), nullable=False),
    sa.Column('due_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('lease_token', sa.String(length=64), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['bot_id'], ['partners_managed_bot.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['order_id'], ['partners_payment_order.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('provider', 'is_test', 'reference', 'kind')
    )
    op.create_index(op.f('ix_partners_payment_receipt_order_id'), 'partners_payment_receipt', ['order_id'], unique=False)
    op.create_index('partners_payment_receipt_claim', 'partners_payment_receipt', ['status', 'due_at'], unique=False)
    op.create_table('partners_payment_domain_event',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('order_id', sa.String(length=36), nullable=False),
    sa.Column('kind', sa.String(length=32), nullable=False),
    sa.Column('sale_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=24), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['order_id'], ['partners_payment_order.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['sale_id'], ['partners_sale.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('order_id', 'kind')
    )
    op.add_column('partners_catalog_item', sa.Column('description', sa.Text(), server_default=sa.text("''"), nullable=False))
    op.add_column('partners_catalog_item', sa.Column('publication_version', sa.Integer(), server_default=sa.text('1'), nullable=False))
    op.add_column('partners_catalog_item', sa.Column('price_cents', sa.BigInteger(), nullable=True))
    op.create_index('partners_catalog_published', 'partners_catalog_item', ['program_id', 'id'], unique=False, postgresql_where=sa.text("state = 'published'"))
    op.add_column('partners_ledger_entry', sa.Column('valuation_kind', sa.String(length=24), server_default=sa.text("'test'"), nullable=False))
    op.add_column('partners_payout_request', sa.Column('asset_amount', sa.String(length=64), nullable=True))
    op.add_column('partners_payout_request', sa.Column('rate_snapshot', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False))
    op.add_column('partners_payout_request', sa.Column('recipient_telegram_id', sa.BigInteger(), nullable=True))
    op.add_column('partners_payout_request', sa.Column('spend_id', sa.String(length=64), nullable=True))
    op.add_column('partners_payout_request', sa.Column('provider_transfer_id', sa.String(length=128), nullable=True))
    op.add_column('partners_payout_request', sa.Column('attempts', sa.Integer(), server_default=sa.text('0'), nullable=False))
    op.add_column('partners_payout_request', sa.Column('due_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False))
    op.add_column('partners_payout_request', sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True))
    op.add_column('partners_payout_request', sa.Column('lease_token', sa.String(length=64), nullable=True))
    op.add_column('partners_payout_request', sa.Column('last_error_code', sa.String(length=64), nullable=True))
    op.create_index('partners_payout_claim', 'partners_payout_request', ['status', 'due_at'], unique=False)
    op.create_unique_constraint(None, 'partners_payout_request', ['spend_id'])
    op.create_unique_constraint(None, 'partners_payout_request', ['provider_transfer_id'])
    op.add_column('partners_sale', sa.Column('order_id', sa.String(length=36), nullable=True))
    op.add_column('partners_sale', sa.Column('instance_id', sa.Integer(), nullable=True))
    op.add_column('partners_sale', sa.Column('bundle_id', sa.Integer(), nullable=True))
    op.add_column('partners_sale', sa.Column('publication_version', sa.Integer(), nullable=True))
    op.add_column('partners_sale', sa.Column('provider', sa.String(length=32), server_default=sa.text("'mock'"), nullable=False))
    op.add_column('partners_sale', sa.Column('original_currency', sa.String(length=8), server_default=sa.text("'USD'"), nullable=False))
    op.add_column('partners_sale', sa.Column('original_amount', sa.String(length=64), server_default=sa.text("''"), nullable=False))
    op.add_column('partners_sale', sa.Column('valuation_kind', sa.String(length=24), server_default=sa.text("'test'"), nullable=False))
    op.add_column('partners_sale', sa.Column('rate_snapshot', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False))
    op.alter_column('partners_sale', 'fee_cents',
               existing_type=sa.BIGINT(),
               nullable=True)
    op.create_unique_constraint(None, 'partners_sale', ['order_id'])
    op.create_foreign_key(None, 'partners_sale', 'partners_catalog_item', ['bundle_id'], ['id'], ondelete='RESTRICT')
    op.create_foreign_key(None, 'partners_sale', 'partners_payment_order', ['order_id'], ['id'], ondelete='RESTRICT')
    op.create_foreign_key(None, 'partners_sale', 'partners_program_assignment', ['instance_id'], ['id'], ondelete='RESTRICT')
    op.add_column('partners_start_event', sa.Column('instance_id', sa.Integer(), nullable=True))
    op.create_foreign_key(None, 'partners_start_event', 'partners_program_assignment', ['instance_id'], ['id'], ondelete='RESTRICT')

    # Replace legacy test-only checks without depending on generated constraint names.
    inspector = sa.inspect(op.get_bind())
    for constraint in inspector.get_check_constraints('partners_catalog_item'):
        op.drop_constraint(constraint["name"], 'partners_catalog_item', type_="check")
    op.create_check_constraint('ck_partners_catalog_item_v3_0', 'partners_catalog_item', "state IN ('draft','published','archived','deleted')")
    op.create_check_constraint('ck_partners_catalog_item_v3_1', 'partners_catalog_item', 'publication_version >= 1')
    op.create_check_constraint('ck_partners_catalog_item_v3_2', 'partners_catalog_item', 'price_cents IS NULL OR price_cents > 0')
    for constraint in inspector.get_check_constraints('partners_sale'):
        op.drop_constraint(constraint["name"], 'partners_sale', type_="check")
    op.create_check_constraint('ck_partners_sale_v3_0', 'partners_sale', 'gross_cents > 0 AND (fee_cents IS NULL OR (fee_cents >= 0 AND fee_cents <= gross_cents))')
    op.create_check_constraint('ck_partners_sale_v3_1', 'partners_sale', 'owner_cents >= 0 AND platform_cents >= 0')
    op.create_check_constraint('ck_partners_sale_v3_2', 'partners_sale', 'gross_cents = coalesce(fee_cents, 0) + owner_cents + platform_cents')
    for constraint in inspector.get_check_constraints('partners_ledger_entry'):
        op.drop_constraint(constraint["name"], 'partners_ledger_entry', type_="check")
    op.create_check_constraint('ck_partners_ledger_entry_v3_0', 'partners_ledger_entry', "kind IN ('commission','reserve','reserve_release','payout','refund')")
    for constraint in inspector.get_check_constraints('partners_payout_request'):
        op.drop_constraint(constraint["name"], 'partners_payout_request', type_="check")
    op.create_check_constraint('ck_partners_payout_request_v3_0', 'partners_payout_request', "status IN ('requested','approved','processing','unknown','paid','rejected')")
    op.create_check_constraint('ck_partners_payout_request_v3_1', 'partners_payout_request', 'amount_cents > 0')
    op.create_check_constraint('ck_partners_payout_request_v3_2', 'partners_payout_request', 'is_test OR amount_cents >= 1000')
    op.execute("INSERT INTO partners_bundle_media(catalog_item_id,media_id,position) SELECT id,media_id,0 FROM partners_catalog_item ON CONFLICT DO NOTHING")
    op.execute("UPDATE partners_sale SET original_amount = (gross_cents::numeric/100)::text")
    op.alter_column('partners_catalog_item', 'description', server_default=None)
    op.alter_column('partners_catalog_item', 'publication_version', server_default=None)
    op.alter_column('partners_ledger_entry', 'valuation_kind', server_default=None)
    op.alter_column('partners_payout_request', 'rate_snapshot', server_default=None)
    op.alter_column('partners_payout_request', 'attempts', server_default=None)
    op.alter_column('partners_payout_request', 'due_at', server_default=None)
    op.alter_column('partners_sale', 'provider', server_default=None)
    op.alter_column('partners_sale', 'original_currency', server_default=None)
    op.alter_column('partners_sale', 'original_amount', server_default=None)
    op.alter_column('partners_sale', 'valuation_kind', server_default=None)
    op.alter_column('partners_sale', 'rate_snapshot', server_default=None)


def downgrade():
    raise RuntimeError("Use a compatible application rollback; financial history must not be dropped")
