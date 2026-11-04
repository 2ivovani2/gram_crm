"""bounded_retention_and_report_snapshots

Revision ID: 0005
Revises: 0004
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None

def upgrade():
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.create_table('partners_report_snapshot',
    sa.Column('key', sa.String(length=128), nullable=False),
    sa.Column('parameters', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('collected_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('retry_after', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('key')
    )
    op.create_index('partners_inbox_retention', 'partners_inbox_event', ['finished_at', 'id'], unique=False, postgresql_where=sa.text("status = 'done'"))
    op.create_index('partners_outbox_cancelled_retention', 'partners_outbox', ['created_at', 'id'], unique=False, postgresql_where=sa.text("status = 'cancelled'"))
    op.create_index('partners_outbox_sent_retention', 'partners_outbox', ['sent_at', 'id'], unique=False, postgresql_where=sa.text("status = 'sent'"))


def downgrade():
    raise RuntimeError("Use a compatible application rollback; do not drop retention indexes and report snapshots")
