"""Bounded bot cleanup and online cascade indexes.

Revision ID: 0042
Revises: 0041
"""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None

INDEXES = (
    ("greeting_delivery", "channel_id"),
    ("greeting_delivery", "contact_id"),
    ("greeting_delivery", "version_id"),
    ("join_request", "channel_id"),
    ("join_request", "contact_id"),
)


def upgrade() -> None:
    # Commit each online index independently; reruns recover interrupted builds.
    with op.get_context().autocommit_block():
        for table, column in INDEXES:
            name = f"ix_{table}_{column}"
            valid = op.get_bind().execute(sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"), {"name": name}).scalar()
            if valid is False:
                op.execute(f"DROP INDEX CONCURRENTLY {name}")
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} ({column})")
    op.add_column("managed_bot", sa.Column("deletion_requested_at", sa.DateTime(timezone=True)))
    op.create_table(
        "bot_deletion_job",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("bot_id", sa.BigInteger(), nullable=False, unique=True),
        sa.Column("owner_id", sa.BigInteger(), sa.ForeignKey("owner.id", ondelete="CASCADE"), nullable=False),
        sa.Column("username", sa.String(64), nullable=False),
        sa.Column("media_keys", JSONB(), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("lease_owner", sa.String(64)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("error", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_bot_deletion_job_owner_id", "bot_deletion_job", ["owner_id"])
    op.create_index("ix_bot_deletion_job_status", "bot_deletion_job", ["status"])
    op.drop_constraint("ck_owner_notification_kind", "owner_notification", type_="check")
    op.create_check_constraint("ck_owner_notification_kind", "owner_notification", "kind IN ('onboarding','announcement','subscription_change','delivery_incident','bot_transfer','bot_deletion')")


def downgrade() -> None:
    # Keep expanded notification kinds while existing completion notices drain.
    op.drop_table("bot_deletion_job")
    op.drop_column("managed_bot", "deletion_requested_at")
    with op.get_context().autocommit_block():
        for table, column in INDEXES:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS ix_{table}_{column}")
