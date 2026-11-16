"""Track the active Telegram screen for each Circles customer."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("circles_customer", sa.Column("screen", JSONB(), nullable=False,
                                               server_default=sa.text("'{}'::jsonb")))


def downgrade():
    op.drop_column("circles_customer", "screen")
