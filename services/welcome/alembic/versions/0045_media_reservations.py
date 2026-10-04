"""Reserve owner media quota before accepting concurrent uploads."""
import sqlalchemy as sa

from alembic import op

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("editor_media", sa.Column("upload_status", sa.String(16), nullable=False, server_default="ready"))
    op.add_column("editor_media", sa.Column("reserved_bytes", sa.BigInteger(), nullable=False, server_default="0"))

    op.add_column("editor_media", sa.Column("cleanup_checked_at", sa.DateTime(timezone=True)))

def downgrade() -> None:
    op.drop_column("editor_media", "cleanup_checked_at")
    op.drop_column("editor_media", "reserved_bytes")
    op.drop_column("editor_media", "upload_status")
