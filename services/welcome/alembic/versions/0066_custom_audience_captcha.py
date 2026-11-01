"""Owner-editable single-button audience captcha."""
from alembic import op

revision = "0066_custom_audience_captcha"
down_revision = "0065_content_setup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='2s'")
    op.execute("ALTER TABLE managed_bot "
               "ADD COLUMN audience_captcha_text text NOT NULL DEFAULT 'Подтвердите, что вы человек.', "
               "ADD COLUMN audience_captcha_button_text varchar(64) NOT NULL DEFAULT '✅ Я человек', "
               "ADD COLUMN audience_captcha_revision integer NOT NULL DEFAULT 0")


def downgrade() -> None:
    op.drop_column("managed_bot", "audience_captcha_revision")
    op.drop_column("managed_bot", "audience_captcha_button_text")
    op.drop_column("managed_bot", "audience_captcha_text")
