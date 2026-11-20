"""Add isolated event aggregates and an append-only financial change journal."""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='2s'")
    op.create_table("circles_analytics_event",
        sa.Column("id", sa.String(64), primary_key=True), sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("customer_id", sa.BigInteger(), nullable=False), sa.Column("is_test", sa.Boolean(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False), sa.Column("data", pg.JSONB(), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True)))
    op.create_index("circles_analytics_pending", "circles_analytics_event", ["at", "id"],
                    postgresql_where=sa.text("processed_at IS NULL"))
    op.create_index("circles_analytics_retention", "circles_analytics_event", ["at", "id"],
                    postgresql_where=sa.text("processed_at IS NOT NULL"))
    op.create_table("circles_analytics_person",
        sa.Column("customer_id", sa.BigInteger(), primary_key=True), sa.Column("is_test", sa.Boolean(), nullable=False),
        sa.Column("first_seen", sa.DateTime(timezone=True)), sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("firsts", pg.JSONB(), nullable=False))
    op.create_index("circles_analytics_cohorts", "circles_analytics_person", ["is_test", "first_seen"])
    op.create_table("circles_analytics_day",
        sa.Column("day", sa.Date(), primary_key=True), sa.Column("customer_id", sa.BigInteger(), primary_key=True),
        sa.Column("is_test", sa.Boolean(), nullable=False), sa.Column("counts", pg.JSONB(), nullable=False))
    op.create_index("circles_analytics_day_realm", "circles_analytics_day", ["is_test", "day"])
    op.create_table("circles_analytics_content_day",
        sa.Column("day", sa.Date(), primary_key=True), sa.Column("is_test", sa.Boolean(), primary_key=True),
        sa.Column("clip_id", sa.Integer(), primary_key=True), sa.Column("author_id", sa.Integer(), nullable=False),
        sa.Column("category", sa.String(8), nullable=False), sa.Column("counts", pg.JSONB(), nullable=False))
    op.create_index("circles_analytics_content_realm", "circles_analytics_content_day", ["is_test", "day"])
    op.create_table("circles_analytics_open_day",
        sa.Column("day", sa.Date(), primary_key=True), sa.Column("customer_id", sa.BigInteger(), primary_key=True),
        sa.Column("clip_id", sa.Integer(), primary_key=True), sa.Column("is_test", sa.Boolean(), nullable=False),
        sa.Column("author_id", sa.Integer(), nullable=False), sa.Column("category", sa.String(8), nullable=False))
    op.create_index("circles_analytics_open_realm", "circles_analytics_open_day", ["is_test", "day"])
    op.create_table("circles_analytics_finance_change",
        sa.Column("id", sa.BigInteger(), primary_key=True), sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("source", sa.Text(), nullable=False), sa.Column("at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("circles_analytics_finance",
        sa.Column("id", sa.Text(), primary_key=True), sa.Column("customer_id", sa.BigInteger(), nullable=False),
        sa.Column("is_test", sa.Boolean(), nullable=False), sa.Column("provider", sa.String(24), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False), sa.Column("status", sa.String(24), nullable=False),
        *[sa.Column(n, sa.BigInteger(), nullable=False) for n in ("units", "usd_cents", "stars")],
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False), sa.Column("paid_at", sa.DateTime(timezone=True)))
    op.create_index("circles_analytics_finance_realm", "circles_analytics_finance", ["is_test", "created_at"])
    op.create_index("circles_analytics_finance_customer", "circles_analytics_finance", ["customer_id", "paid_at"])
    op.create_table("circles_analytics_finance_total",
        sa.Column("is_test", sa.Boolean(), primary_key=True), sa.Column("kind", sa.String(8), primary_key=True),
        sa.Column("units", sa.BigInteger(), primary_key=True),
        *[sa.Column(n, sa.BigInteger(), nullable=False) for n in ("paid", "usd_cents", "stars", "review")])
    # Append only: reporting never holds a lock that a payment update must acquire.
    op.execute("""CREATE FUNCTION circles_analytics_finance_changed() RETURNS trigger LANGUAGE plpgsql
      SET search_path=pg_catalog,public AS $$ BEGIN
      IF TG_TABLE_NAME='circles_order' THEN
        INSERT INTO public.circles_analytics_finance_change(kind,source,at) VALUES('order',NEW.id,clock_timestamp());
      ELSIF NEW.scope LIKE 'circles:grant:%' AND NEW.response IS NOT NULL THEN
        INSERT INTO public.circles_analytics_finance_change(kind,source,at)
          VALUES('grant',NEW.scope || '/' || NEW.key,clock_timestamp());
      END IF;
      RETURN NEW; END $$""")
    op.execute("""CREATE TRIGGER circles_analytics_order_change AFTER INSERT OR UPDATE OF status,paid_at
      ON circles_order FOR EACH ROW EXECUTE FUNCTION circles_analytics_finance_changed()""")
    op.execute("""CREATE TRIGGER circles_analytics_grant_change AFTER INSERT OR UPDATE OF response
      ON partners_idempotency FOR EACH ROW EXECUTE FUNCTION circles_analytics_finance_changed()""")


def downgrade():
    raise RuntimeError("Disable analytics and retain compatible tables and financial change receipts.")
