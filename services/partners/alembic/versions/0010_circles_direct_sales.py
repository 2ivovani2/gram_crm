"""Add direct Circles orders and notification settings without rewriting history."""
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.execute("""ALTER TABLE circles_customer
        ADD COLUMN trial_remaining INTEGER NOT NULL DEFAULT 0 CHECK (trial_remaining BETWEEN 0 AND 3),
        ADD COLUMN delivery_blocked BOOLEAN NOT NULL DEFAULT false""")
    op.execute("""ALTER TABLE circles_author
        ADD COLUMN telegram_username VARCHAR(32),
        ADD COLUMN photo_id VARCHAR(36) REFERENCES partners_media(id),
        ADD COLUMN price_cents BIGINT CHECK (price_cents > 0),
        ADD COLUMN resale_allowed BOOLEAN NOT NULL DEFAULT false""")
    op.execute("ALTER TABLE circles_clip ADD COLUMN price_cents BIGINT CHECK (price_cents > 0)")
    op.execute("""ALTER TABLE circles_order
        ALTER COLUMN pack_id DROP NOT NULL,
        ADD COLUMN target_id INTEGER,
        ADD COLUMN purchase JSONB,
        DROP CONSTRAINT circles_order_snapshot_check,
        ADD CONSTRAINT circles_order_snapshot_check CHECK (units > 0 AND price_cents > 0 AND (
          (kind IN ('views','reveals') AND pack_id IS NOT NULL AND target_id IS NULL AND purchase IS NULL)
          OR (kind IN ('clip','author') AND pack_id IS NULL AND target_id IS NOT NULL AND purchase IS NOT NULL)
        ))""")
    op.execute("""CREATE INDEX circles_order_direct_lookup
        ON circles_order(customer_id, kind, target_id, status) WHERE target_id IS NOT NULL""")
    op.execute("""CREATE TABLE circles_notice_config (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        enabled BOOLEAN NOT NULL,
        interval_hours INTEGER NOT NULL CHECK (interval_hours IN (3,4)),
        message VARCHAR(500) NOT NULL
    )""")


def downgrade():
    raise RuntimeError("Direct Circles orders and entitlements cannot be downgraded")
