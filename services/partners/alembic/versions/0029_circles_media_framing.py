"""Keep immutable circle masters and the absolute framing used for each version."""
from alembic import op

revision = "0029_circles_media_framing"
down_revision = "0028_circles_task_join_request"
branch_labels = depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='250ms'")
    op.execute("ALTER TABLE partners_media ADD COLUMN source_media_id VARCHAR(36) "
               "REFERENCES partners_media(id) ON DELETE RESTRICT, ADD COLUMN framing JSONB")
    op.execute("CREATE INDEX ix_partners_media_source_media_id ON partners_media(source_media_id)")


def downgrade():
    raise RuntimeError("Keep source masters and framing; roll back the application instead")
