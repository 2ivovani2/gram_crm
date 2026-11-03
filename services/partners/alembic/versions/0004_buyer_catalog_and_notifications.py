"""buyer_catalog_and_notifications

Revision ID: 0004
Revises: 0003
"""
import sqlalchemy as sa

from alembic import op

revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None

def upgrade():
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.create_table('partners_buyer_notification_state',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('bot_id', sa.Integer(), nullable=False),
    sa.Column('instance_id', sa.Integer(), nullable=False),
    sa.Column('telegram_user_id', sa.BigInteger(), nullable=False),
    sa.Column('is_test', sa.Boolean(), nullable=False),
    sa.Column('opted_out', sa.Boolean(), nullable=False),
    sa.Column('generation', sa.Integer(), nullable=False),
    sa.Column('last_activity_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('due_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint('generation >= 1 AND telegram_user_id > 0'),
    sa.ForeignKeyConstraint(['bot_id'], ['partners_managed_bot.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['instance_id'], ['partners_program_assignment.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('instance_id', 'telegram_user_id', 'is_test')
    )
    op.create_index('partners_buyer_notification_due', 'partners_buyer_notification_state', ['due_at', 'id'], unique=False, postgresql_where=sa.text('due_at IS NOT NULL'))
    op.create_table('partners_buyer_grant',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('order_id', sa.String(length=36), nullable=False),
    sa.Column('bot_id', sa.Integer(), nullable=False),
    sa.Column('instance_id', sa.Integer(), nullable=False),
    sa.Column('buyer_telegram_id', sa.BigInteger(), nullable=False),
    sa.Column('bundle_id', sa.Integer(), nullable=False),
    sa.Column('publication_version', sa.Integer(), nullable=False),
    sa.Column('is_test', sa.Boolean(), nullable=False),
    sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint('buyer_telegram_id > 0 AND publication_version >= 1'),
    sa.ForeignKeyConstraint(['bot_id'], ['partners_managed_bot.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['bundle_id'], ['partners_catalog_item.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['instance_id'], ['partners_program_assignment.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['order_id'], ['partners_payment_order.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('order_id')
    )
    op.create_index('partners_buyer_grant_lookup', 'partners_buyer_grant', ['instance_id', 'buyer_telegram_id', 'is_test', 'id'], unique=False)
    op.create_index('partners_client_pending_activity', 'partners_inbox_event', ['bot_id', 'actor_telegram_id', 'created_at'], unique=False, postgresql_where=sa.text("source_key LIKE 'client:%' AND status IN ('pending','processing')"))
    op.add_column('partners_outbox', sa.Column('notification_state_id', sa.Integer(), nullable=True))
    op.add_column('partners_outbox', sa.Column('notification_generation', sa.Integer(), nullable=True))
    op.create_unique_constraint('partners_outbox_notice_generation', 'partners_outbox', ['notification_state_id', 'notification_generation'])
    op.create_foreign_key('partners_outbox_notice_state_fk', 'partners_outbox', 'partners_buyer_notification_state', ['notification_state_id'], ['id'], ondelete='RESTRICT')
    op.create_check_constraint('partners_outbox_notice_pair', 'partners_outbox',
        '(notification_state_id IS NULL AND notification_generation IS NULL) OR '
        '(notification_state_id IS NOT NULL AND notification_generation IS NOT NULL AND notification_generation > 0)')
    op.create_index('partners_payment_domain_pending', 'partners_payment_domain_event', ['status', 'id'])

def downgrade():
    raise RuntimeError("Use a compatible application rollback; buyer access and notification history must not be dropped")
