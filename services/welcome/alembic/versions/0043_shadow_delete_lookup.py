"""Keep shadow-job deletion on its text/bigint unique index.

Revision ID: 0043
Revises: 0042
"""
from alembic import op

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Preserve the installed trigger's other branches and existing compatibility
    # fixes. TG_TABLE_NAME is NAME; comparing it to VARCHAR uses name/text
    # equality outside the text index operator family, scanning once per row.
    op.execute("""
        DO $migration$
        DECLARE definition text;
        BEGIN
          definition := pg_get_functiondef('gramly_sync_delivery_job()'::regprocedure);
          IF position('source_kind=TG_TABLE_NAME::text AND source_id=OLD.id' IN definition) > 0 THEN
            RETURN;
          END IF;
          IF position('source_kind=TG_TABLE_NAME AND source_id=OLD.id' IN definition) = 0 THEN
            RAISE EXCEPTION 'Unexpected shadow deletion trigger definition';
          END IF;
          EXECUTE replace(definition,
            'source_kind=TG_TABLE_NAME AND source_id=OLD.id',
            'source_kind=TG_TABLE_NAME::text AND source_id=OLD.id');
        END $migration$;
    """)


def downgrade() -> None:
    # The cast is backward compatible; rollback must not restore a table scan.
    pass
