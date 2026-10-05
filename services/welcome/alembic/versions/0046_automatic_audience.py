"""Record verified personal-dialog access independently of optional consent."""

from alembic import op

revision = "0046_audience"
down_revision = "0045"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Historical evidence is backfilled by the bounded operator command, not
    # an unbounded table rewrite inside the schema migration transaction.
    op.execute("ALTER TABLE contact ADD COLUMN personal_dialog_started_at TIMESTAMPTZ")


def downgrade() -> None:
    op.execute("ALTER TABLE contact DROP COLUMN personal_dialog_started_at")
