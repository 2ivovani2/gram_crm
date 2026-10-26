"""Independent event scenarios and one durable execution state per bot/contact."""

import sqlalchemy as sa

from alembic import op

revision = "0064_flow_scenarios"
down_revision = "0063_usdt_wallet"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("flow_delivery", "channel_id", existing_type=sa.BigInteger(), nullable=True)
    op.drop_constraint("ck_content_flow_kind", "content_flow", type_="check")
    op.create_check_constraint(
        "ck_content_flow_kind", "content_flow", "kind IN ('welcome','farewell','scenario')"
    )
    op.create_table(
        "flow_scenario",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "bot_id", sa.BigInteger(), sa.ForeignKey("managed_bot.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "flow_id",
            sa.BigInteger(),
            sa.ForeignKey("content_flow.id", ondelete="CASCADE"),
            unique=True,
            nullable=False,
        ),
        sa.Column("trigger", sa.String(16), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), sa.ForeignKey("channel.id", ondelete="CASCADE")),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("idle_seconds", sa.Integer(), nullable=False, server_default="3600"),
        sa.Column("repeat", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("continue_after_subscription", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("availability_error", sa.String(128), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "trigger IN ('idle','join_request','joined','text')", name="ck_flow_scenario_trigger"
        ),
        sa.CheckConstraint("idle_seconds BETWEEN 60 AND 15552000", name="ck_flow_scenario_idle"),
        sa.CheckConstraint(
            "trigger IN ('idle','text') OR channel_id IS NOT NULL OR NOT enabled",
            name="ck_flow_scenario_channel",
        ),
    )
    op.create_index("ix_flow_scenario_bot_id", "flow_scenario", ["bot_id"])
    op.create_index("ix_flow_scenario_channel_id", "flow_scenario", ["channel_id"])
    op.create_index(
        "uq_flow_scenario_trigger",
        "flow_scenario",
        [
            "bot_id",
            "trigger",
            sa.text("(CASE WHEN trigger IN ('idle','text') THEN 0 ELSE coalesce(channel_id,-flow_id) END)"),
        ],
        unique=True,
    )
    op.create_table(
        "flow_execution_state",
        sa.Column(
            "bot_id", sa.BigInteger(), sa.ForeignKey("managed_bot.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column(
            "contact_id", sa.BigInteger(), sa.ForeignKey("contact.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("origin_channel_id", sa.BigInteger(), sa.ForeignKey("channel.id", ondelete="SET NULL")),
        sa.Column(
            "active_delivery_id", sa.BigInteger(), sa.ForeignKey("flow_delivery.id", ondelete="SET NULL")
        ),
        sa.Column("execution_epoch", sa.Uuid(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("generation", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("last_update_id", sa.BigInteger(), nullable=False, server_default="-1"),
        sa.Column("phase", sa.String(16), nullable=False, server_default="running"),
        sa.Column("trigger", sa.String(16), nullable=False, server_default="main"),
        sa.Column("trigger_channel_id", sa.BigInteger()),
        sa.Column("idle_used", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "last_activity_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("idle_due_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("phase IN ('running','idle','paused','stopped')", name="ck_flow_execution_phase"),
    )
    op.create_index(
        "ix_flow_execution_state_active_delivery_id", "flow_execution_state", ["active_delivery_id"]
    )
    op.create_index(
        "ix_flow_execution_retire",
        "flow_execution_state",
        ["last_activity_at"],
        postgresql_where=sa.text(
            "phase IN ('paused','stopped') AND active_delivery_id IS NULL AND idle_due_at IS NULL"
        ),
    )
    op.create_index(
        "ix_flow_execution_due",
        "flow_execution_state",
        ["idle_due_at"],
        postgresql_where=sa.text("idle_due_at IS NOT NULL"),
    )


def downgrade() -> None:
    # Published scenario content and durable timers must not be silently discarded.
    raise RuntimeError("Disable flow_scenarios and roll back runtime; scenario data is preserved")
