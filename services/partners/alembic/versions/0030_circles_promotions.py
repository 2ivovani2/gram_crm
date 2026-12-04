"""Durable promotion promises, gifts and incremental reporting."""
from alembic import op

revision = "0030_circles_promotions"
down_revision = "0029_circles_media_framing"
branch_labels = depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='250ms'")
    op.execute("""CREATE TABLE circles_promotion (
      id BIGSERIAL PRIMARY KEY, interface_bot_id BIGINT NOT NULL, is_test BOOLEAN NOT NULL,
      enabled BOOLEAN NOT NULL, notices_enabled BOOLEAN NOT NULL, version INTEGER NOT NULL,
      title VARCHAR(128) NOT NULL, message VARCHAR(1000) NOT NULL, rich_text JSONB,
      template_ids JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL,
      UNIQUE(interface_bot_id,is_test))""")
    op.execute("""CREATE TABLE circles_promotion_gift (
      order_id VARCHAR(36) PRIMARY KEY REFERENCES circles_order(id),
      promotion_id BIGINT NOT NULL REFERENCES circles_promotion(id), customer_id BIGINT NOT NULL REFERENCES circles_customer(id),
      interface_bot_id BIGINT NOT NULL, is_test BOOLEAN NOT NULL, version INTEGER NOT NULL,
      status VARCHAR(16) NOT NULL CHECK(status IN ('pending','waiting','issued','review')),
      author_id INTEGER REFERENCES circles_author(id), purchase JSONB,
      due_at TIMESTAMPTZ NOT NULL, created_at TIMESTAMPTZ NOT NULL, issued_at TIMESTAMPTZ)""")
    op.execute("CREATE INDEX circles_promotion_gift_due ON circles_promotion_gift(due_at,order_id) WHERE status IN ('pending','waiting')")
    op.execute("CREATE INDEX circles_promotion_gift_customer ON circles_promotion_gift(customer_id,author_id)")
    op.execute("CREATE INDEX circles_promotion_gift_registry ON circles_promotion_gift(promotion_id,created_at DESC,order_id)")
    op.execute("""CREATE TABLE circles_promotion_change (
      id BIGSERIAL PRIMARY KEY, key VARCHAR(100) UNIQUE NOT NULL, promotion_id BIGINT NOT NULL REFERENCES circles_promotion(id),
      at TIMESTAMPTZ NOT NULL, data JSONB NOT NULL, processed_at TIMESTAMPTZ)""")
    op.execute("CREATE INDEX circles_promotion_change_pending ON circles_promotion_change(id) WHERE processed_at IS NULL")
    op.execute("CREATE INDEX circles_promotion_behavior_retention ON circles_promotion_change(processed_at,id) WHERE key LIKE 'event:%' AND processed_at IS NOT NULL")
    op.execute("ALTER TABLE circles_campaign ADD COLUMN promotion_id BIGINT REFERENCES circles_promotion(id)")
    op.execute("CREATE INDEX circles_campaign_promotion ON circles_campaign(promotion_id,id DESC) WHERE promotion_id IS NOT NULL")


def downgrade():
    raise RuntimeError("Keep promised gifts and financial links; roll back the application instead")
