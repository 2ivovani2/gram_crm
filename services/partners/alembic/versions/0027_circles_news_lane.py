"""Immediate news lane, preserving attempts and recurring-only limits."""
from alembic import op

revision = '0027_circles_news_lane'
down_revision = '0026_circles_engagement'
branch_labels = depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='250ms'")
    op.execute("ALTER TABLE circles_campaign ADD COLUMN recipient_cursor BIGINT NOT NULL DEFAULT 0")
    op.execute("ALTER TABLE circles_campaign ADD COLUMN scan_complete BOOLEAN NOT NULL DEFAULT false")
    op.execute("UPDATE circles_campaign SET scan_complete=true WHERE kind='recurring' OR created_at < now()-interval '24 hours'")
    op.execute("UPDATE circles_campaign SET ready_at=LEAST(ready_at,now()) WHERE kind IN ('task','clip') AND NOT scan_complete")
    op.execute("UPDATE circles_campaign_policy SET scan_due_at=now()")
    op.execute("CREATE INDEX circles_campaign_news_scan ON circles_campaign (interface_bot_id,is_test,created_at,id) WHERE kind IN ('task','clip') AND NOT scan_complete")
    op.execute("ALTER TABLE circles_campaign_recipient DROP CONSTRAINT circles_campaign_recipient_status")
    op.execute("ALTER TABLE circles_campaign_recipient ADD CONSTRAINT circles_campaign_recipient_status CHECK (status IN ('scheduled','queued','sending','sent','unknown','error','cancelled'))")
    op.execute("CREATE INDEX circles_campaign_recipient_scheduled ON circles_campaign_recipient (interface_bot_id,is_test,campaign_id,id) WHERE status='scheduled'")
    # Old workers omit the field. Treat those attempts conservatively as
    # recurring until their saved campaign kind is classified after rollout.
    op.execute("ALTER TABLE circles_campaign_attempt ADD COLUMN is_recurring BOOLEAN NOT NULL DEFAULT true")
    op.execute('''DO $$ DECLARE cursor_id BIGINT:=0; next_id BIGINT; upper_id BIGINT;
BEGIN
 SELECT COALESCE(max(id),0) INTO upper_id FROM circles_campaign_attempt;
 LOOP
  SELECT max(id) INTO next_id FROM (SELECT id FROM circles_campaign_attempt WHERE id>cursor_id AND id<=upper_id ORDER BY id LIMIT 500) batch;
  EXIT WHEN next_id IS NULL;
  UPDATE circles_campaign_attempt a SET is_recurring=(c.kind='recurring')
   FROM circles_campaign_recipient r JOIN circles_campaign c ON c.id=r.campaign_id
   WHERE a.recipient_id=r.id AND a.id>cursor_id AND a.id<=next_id
     AND a.is_recurring IS DISTINCT FROM (c.kind='recurring');
  cursor_id:=next_id;
 END LOOP;
END $$''')
    op.execute("CREATE INDEX circles_campaign_attempt_recurring ON circles_campaign_attempt (customer_id,at) WHERE is_recurring")


def downgrade():
    raise RuntimeError('Preserve news recipients and attempt history; roll back the application instead')
