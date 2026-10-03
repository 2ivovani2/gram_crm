"""Match trigger NAME collation to the shadow-job text index.

Revision ID: 0044
Revises: 0043
"""
from alembic import op

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # TG_TABLE_NAME keeps NAME's C collation even after ::text. The index
    # uses the column's database-default collation; match it explicitly.
    op.execute("""
        DO $migration$
        DECLARE definition text;
        BEGIN
          definition := pg_get_functiondef('gramly_sync_delivery_job()'::regprocedure);
          IF position('source_kind=TG_TABLE_NAME::text COLLATE "default" AND source_id=OLD.id' IN definition) > 0 THEN
            RETURN;
          END IF;
          IF position('source_kind=TG_TABLE_NAME::text AND source_id=OLD.id' IN definition) = 0 THEN
            RAISE EXCEPTION 'Unexpected shadow deletion trigger definition';
          END IF;
          EXECUTE replace(definition,
            'source_kind=TG_TABLE_NAME::text AND source_id=OLD.id',
            'source_kind=TG_TABLE_NAME::text COLLATE "default" AND source_id=OLD.id');
        END $migration$;
    """)


def downgrade() -> None:
    # The cast is backward compatible; rollback must not restore a table scan.
    pass
