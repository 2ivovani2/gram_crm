"""Isolated content setup requests; published and owner drafts keep their identities."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0065_content_setup"
down_revision = "0064_flow_scenarios"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_owner_notification_kind", "owner_notification", type_="check")
    op.create_check_constraint(
        "ck_owner_notification_kind",
        "owner_notification",
        "kind IN ('onboarding','announcement','subscription_change','delivery_incident','bot_transfer','bot_deletion','content_setup')",
    )
    op.create_table(
        "content_setup_request",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("owner_id", sa.BigInteger(), sa.ForeignKey("owner.id", ondelete="CASCADE"), nullable=False),
        sa.Column("delegate_username", sa.String(32), nullable=False),
        sa.Column("delegate_owner_id", sa.BigInteger(), sa.ForeignKey("owner.id", ondelete="SET NULL")),
        sa.Column("delegate_telegram_id", sa.BigInteger()),
        sa.Column("status", sa.String(32), nullable=False, server_default="sent"),
        sa.Column("status_revision", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("package_revision", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("submitted_package_revision", sa.BigInteger()),
        sa.Column("review_hash", sa.String(64)),
        sa.Column("review_live_hash", sa.String(64)),
        sa.Column("review_package_revision", sa.BigInteger()),
        sa.Column("invite_hash", sa.String(64), unique=True),
        sa.Column("invite_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("submitted_at", sa.DateTime(timezone=True)),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.Column("payload_purged_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "status IN ('sent','accepted','in_work','awaiting_owner','published','cancelled_by_owner','cancelled_by_configurer')",
            name="ck_content_setup_status",
        ),
    )
    for field in ("owner_id", "delegate_username", "delegate_owner_id", "status", "closed_at"):
        op.create_index("ix_content_setup_request_" + field, "content_setup_request", [field])
    op.create_index(
        "uq_content_setup_open_owner",
        "content_setup_request",
        ["owner_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('sent','accepted','in_work','awaiting_owner')"),
    )
    op.add_column("content_flow", sa.Column("setup_request_id", sa.BigInteger()))
    op.create_foreign_key(
        "fk_content_flow_setup_request",
        "content_flow",
        "content_setup_request",
        ["setup_request_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_content_flow_setup_request_id", "content_flow", ["setup_request_id"])
    op.add_column(
        "content_flow_version",
        sa.Column("publish_conflict", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.execute("""
      CREATE FUNCTION guard_setup_draft_conflict() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF NEW.status='published' AND NEW.publish_conflict THEN
          RAISE EXCEPTION 'Resolve the published content conflict first'
            USING ERRCODE='23514', CONSTRAINT='content_setup_draft_conflict';
        END IF;
        RETURN NEW;
      END $$;
    """)
    op.execute("""
      CREATE TRIGGER content_setup_draft_conflict BEFORE INSERT OR UPDATE ON content_flow_version
        FOR EACH ROW EXECUTE FUNCTION guard_setup_draft_conflict();
    """)
    op.create_table(
        "content_setup_bot",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "request_id",
            sa.BigInteger(),
            sa.ForeignKey("content_setup_request.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("bot_id", sa.BigInteger(), sa.ForeignKey("managed_bot.id", ondelete="SET NULL")),
        sa.Column("bot_name", sa.String(128), nullable=False, server_default=""),
        sa.UniqueConstraint("request_id", "bot_id", name="uq_content_setup_bot"),
    )
    op.create_index("ix_content_setup_bot_request_id", "content_setup_bot", ["request_id"])
    op.create_index("ix_content_setup_bot_bot_id", "content_setup_bot", ["bot_id"])
    op.create_table(
        "content_setup_flow",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "request_bot_id",
            sa.BigInteger(),
            sa.ForeignKey("content_setup_bot.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("target_flow_id", sa.BigInteger(), sa.ForeignKey("content_flow.id", ondelete="SET NULL")),
        sa.Column(
            "editor_flow_id",
            sa.BigInteger(),
            sa.ForeignKey("content_flow.id", ondelete="SET NULL"),
            unique=True,
        ),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("base_snapshot", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "proposed_settings", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column("result_snapshot", postgresql.JSONB()),
        sa.Column("removed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.UniqueConstraint("request_bot_id", "target_flow_id", name="uq_content_setup_target"),
    )
    op.create_index("ix_content_setup_flow_request_bot_id", "content_setup_flow", ["request_bot_id"])
    op.create_table(
        "content_setup_media",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "request_id",
            sa.BigInteger(),
            sa.ForeignKey("content_setup_request.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("editor_media_id", sa.Uuid(), sa.ForeignKey("editor_media.id", ondelete="SET NULL")),
        sa.Column("storage_key", sa.String(1024), nullable=False),
        sa.Column("descriptor", postgresql.JSONB(), nullable=False),
        sa.UniqueConstraint("request_id", "storage_key", name="uq_content_setup_media"),
    )
    for field in ("request_id", "editor_media_id", "storage_key"):
        op.create_index("ix_content_setup_media_" + field, "content_setup_media", [field])
    op.create_table(
        "content_setup_event",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "request_id",
            sa.BigInteger(),
            sa.ForeignKey("content_setup_request.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("actor_id", sa.BigInteger(), sa.ForeignKey("owner.id", ondelete="SET NULL")),
        sa.Column("actor_telegram_id", sa.BigInteger()),
        sa.Column("event_key", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False, server_default=""),
        sa.Column("context", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("request_id", "event_key", name="uq_content_setup_event"),
    )
    op.create_index("ix_content_setup_event_request_id", "content_setup_event", ["request_id"])
    op.create_index("ix_content_setup_event_created_at", "content_setup_event", ["created_at"])


def downgrade() -> None:
    raise RuntimeError(
        "Disable new entry points and revoke active access before runtime rollback; content and audit are preserved"
    )
