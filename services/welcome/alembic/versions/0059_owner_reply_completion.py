"""Record terminal reply transitions without changing running Owner workers."""
from alembic import op

revision = "0059_owner_reply_completion"
down_revision = "0058_dashboard_contact_indexes"
branch_labels = None
depends_on = None

COMPLETION_TRIGGER = """
CREATE FUNCTION owner_reply_completion() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status IN ('delivered','blocked','failed','superseded') THEN
    IF TG_OP = 'INSERT' THEN
      NEW.completed_at := coalesce(NEW.completed_at,NEW.delivered_at,clock_timestamp());
    ELSIF OLD.status IS DISTINCT FROM NEW.status THEN
      NEW.completed_at := clock_timestamp();
    END IF;
  ELSE
    NEW.completed_at := NULL;
  END IF;
  RETURN NEW;
END $$;
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='1s'")
    op.execute("SET LOCAL statement_timeout='2s'")
    op.execute("ALTER TABLE owner_reply ADD COLUMN completed_at timestamptz")
    # Historical non-delivered completion cannot be reconstructed from creation.
    op.execute(COMPLETION_TRIGGER)
    op.execute("CREATE TRIGGER owner_reply_completion BEFORE INSERT OR UPDATE ON owner_reply "
               "FOR EACH ROW EXECUTE FUNCTION owner_reply_completion()")


def downgrade() -> None:
    op.execute("DROP TRIGGER owner_reply_completion ON owner_reply")
    op.execute("DROP FUNCTION owner_reply_completion()")
    op.execute("ALTER TABLE owner_reply DROP COLUMN completed_at")
