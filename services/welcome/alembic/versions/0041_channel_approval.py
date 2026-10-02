"""Preserve existing approval settings while introducing channel policies.

Revision ID: 0041
Revises: 0040
"""

import sqlalchemy as sa

from alembic import op

revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None


def _approval_deadline(old: str, new: str) -> None:
    # Retain the shared trigger verbatim except the approval-specific deadline.
    op.execute(f"""DO $$ DECLARE ddl text; BEGIN
        ddl := pg_get_functiondef('gramly_sync_delivery_job()'::regprocedure);
        IF position('{old}' in ddl) = 0 THEN
            RAISE EXCEPTION 'Unexpected delivery job trigger definition';
        END IF;
        EXECUTE replace(ddl, '{old}', '{new}');
    END $$""")


def upgrade() -> None:
    op.add_column("channel", sa.Column("auto_approve", sa.Boolean(), nullable=False, server_default="false"))
    op.add_column(
        "channel", sa.Column("approval_delay_seconds", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column("channel", sa.Column("approval_revision", sa.Integer(), nullable=False, server_default="0"))
    op.create_check_constraint(
        "ck_channel_approval_delay", "channel", "approval_delay_seconds BETWEEN 0 AND 15552000"
    )
    op.execute("""UPDATE channel c SET auto_approve=b.auto_approve,
                  approval_delay_seconds=b.approval_delay_seconds FROM managed_bot b WHERE b.id=c.bot_id""")
    op.add_column("join_request", sa.Column("approval_not_before_at", sa.DateTime(timezone=True)))
    # Preserve scheduled times; changing this column does not fire queue triggers.
    op.execute("""UPDATE join_request SET approval_not_before_at=COALESCE(due_at,
                  created_at + delay_snapshot_seconds * interval '1 second')
                  WHERE status IN ('pending','scheduled','processing')""")
    op.execute("""INSERT INTO feature_flag(key, enabled, config) VALUES ('channel_approval', false, '{}')
                  ON CONFLICT (key) DO NOTHING""")
    # Acceptance doesn't use Telegram's short-lived address and has no five-minute deadline.
    _approval_deadline(
        "COALESCE(NEW.user_chat_id,c.telegram_id), NEW.message_window_expires_at",
        "COALESCE(NEW.user_chat_id,c.telegram_id), NULL",
    )
    op.execute("""UPDATE delivery_job SET deadline_at=NULL WHERE source_kind='join_request'
                  AND status IN ('pending','retry','signaled','processing')""")


def downgrade() -> None:
    _approval_deadline(
        "COALESCE(NEW.user_chat_id,c.telegram_id), NULL",
        "COALESCE(NEW.user_chat_id,c.telegram_id), NEW.message_window_expires_at",
    )
    op.execute("DELETE FROM feature_flag WHERE key='channel_approval'")
    op.drop_column("join_request", "approval_not_before_at")
    op.drop_constraint("ck_channel_approval_delay", "channel", type_="check")
    for name in ("approval_revision", "approval_delay_seconds", "auto_approve"):
        op.drop_column("channel", name)
