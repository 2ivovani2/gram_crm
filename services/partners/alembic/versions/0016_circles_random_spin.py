"""Persist one-credit random Circles operations across worker restarts."""
import sqlalchemy as sa

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.create_table("circles_random_spin",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("customer_id", sa.BigInteger(), sa.ForeignKey("circles_customer.id"), nullable=False),
        sa.Column("clip_id", sa.Integer(), sa.ForeignKey("circles_clip.id"), nullable=False),
        sa.Column("stage", sa.String(16), nullable=False),
        *[sa.Column(name + "_outbox_id", sa.Integer(), sa.ForeignKey("partners_outbox.id", ondelete="SET NULL"))
          for name in ("dice", "text", "video")],
        sa.Column("reveal_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("stage IN ('dice','text','video','done','failed','unknown')", name="circles_random_stage_check"))
    op.create_index("circles_random_active_customer", "circles_random_spin", ["customer_id"], unique=True,
                    postgresql_where=sa.text("stage IN ('dice','text','video')"))
    op.create_index("circles_random_active", "circles_random_spin", ["created_at"],
                    postgresql_where=sa.text("stage IN ('dice','text','video')"))


def downgrade():
    raise RuntimeError("Disable new spins and keep their access, operation history and compatible table.")
