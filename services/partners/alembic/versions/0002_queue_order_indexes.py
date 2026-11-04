"""Bounded owner sequencing and chat ordering lookups.

Revision ID: 0002
Revises: 0001
"""
import sqlalchemy as sa

from alembic import op

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None

def upgrade():
    # Existing queues remain writable if this migration follows an earlier pilot.
    with op.get_context().autocommit_block():
        # A failed concurrent build can leave either a valid or an invalid index behind.
        op.drop_index("partners_owner_pending_order", table_name="partners_inbox_event",
                      postgresql_concurrently=True, if_exists=True)
        op.create_index("partners_owner_pending_order", "partners_inbox_event", ["actor_telegram_id", "id"],
                        postgresql_where=sa.text("source_key = 'owner' AND status IN ('pending','processing')"),
                        postgresql_concurrently=True)
        op.drop_index("partners_outbox_chat_pending", table_name="partners_outbox",
                      postgresql_concurrently=True, if_exists=True)
        op.create_index("partners_outbox_chat_pending", "partners_outbox", ["bot_id", "chat_id", "id"],
                        postgresql_where=sa.text("status IN ('pending','processing')"), postgresql_concurrently=True)

def downgrade():
    with op.get_context().autocommit_block():
        op.drop_index("partners_outbox_chat_pending", table_name="partners_outbox", postgresql_concurrently=True)
        op.drop_index("partners_owner_pending_order", table_name="partners_inbox_event", postgresql_concurrently=True)
