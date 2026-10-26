"""Remember when a View user was asked for a replacement invitation."""

import sqlalchemy as sa

from alembic import op

revision = "0062_private_link_replacement"
down_revision = "0061_retention_autovacuum"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("view_user_state", sa.Column("private_link_waiting_since", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("view_user_state", "private_link_waiting_since")
