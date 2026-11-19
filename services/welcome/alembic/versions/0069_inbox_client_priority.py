"""Online indexes for urgent client updates and per-user ordering."""

from alembic import op

revision = "0069_inbox_client_priority"
down_revision = "0068_channel_approval_batch"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_inbox_client_actor_order ON inbox_event (source_key,actor_id,update_id) WHERE bot_id IS NOT NULL AND actor_id IS NOT NULL AND status IN ('pending','retry','processing')"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_inbox_client_priority ON inbox_event (source_key,available_at,id) WHERE bot_id IS NOT NULL AND status IN ('pending','retry') AND (payload ?| ARRAY['chat_join_request','callback_query','my_chat_member'] OR payload #>> '{message,chat,type}' = 'private')"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_inbox_client_priority")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_inbox_client_actor_order")
