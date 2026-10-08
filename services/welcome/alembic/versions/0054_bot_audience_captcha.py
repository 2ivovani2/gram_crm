"""Optional per-bot captcha for new broadcast subscribers."""
from alembic import op

revision = "0054_bot_audience_captcha"
down_revision = "0053_broadcast_progress"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='1s'")
    op.execute("SET LOCAL statement_timeout='2s'")
    op.execute("ALTER TABLE managed_bot ADD COLUMN audience_captcha_enabled boolean NOT NULL DEFAULT false, "
               "ADD COLUMN audience_captcha_enabled_at timestamptz")


def downgrade() -> None:
    op.drop_column("managed_bot", "audience_captcha_enabled_at")
    op.drop_column("managed_bot", "audience_captcha_enabled")
