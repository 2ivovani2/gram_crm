"""Share Telegram file identifiers between worker replicas."""
import sqlalchemy as sa

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.create_table("partners_telegram_media",
        sa.Column("media_id", sa.String(36), sa.ForeignKey("partners_media.id"), primary_key=True),
        sa.Column("scope", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(16), primary_key=True),
        sa.Column("file_id_ciphertext", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))


def downgrade():
    raise RuntimeError("Roll back worker images without removing the compatible media cache.")
