"""Exact compact audience registry, permanent counters and bounded replay receipts."""
from alembic import op

revision = "0050_retention_history"
down_revision = "0049_dashboard_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='1s'")
    op.execute("""CREATE TABLE contact_registry (
        digest BYTEA PRIMARY KEY, bot_telegram_id BIGINT NOT NULL,
        first_seen_at TIMESTAMPTZ NOT NULL)""")
    op.execute("CREATE INDEX ix_contact_registry_bot_telegram_id ON contact_registry(bot_telegram_id)")
    op.execute("""CREATE TABLE contact_registry_counter (
        bot_telegram_id BIGINT PRIMARY KEY, registered BIGINT NOT NULL CHECK (registered>=0))""")
    op.execute("""CREATE TABLE contact_registry_state (
        id INTEGER PRIMARY KEY, key_fingerprint VARCHAR(64) NOT NULL,
        cursor BIGINT NOT NULL DEFAULT 0, complete BOOLEAN NOT NULL DEFAULT false)""")
    for table in ("delivery_history_daily", "delivery_operation_history_daily"):
        extra = ",kind VARCHAR(16) NOT NULL DEFAULT 'welcome',expired_window_count BIGINT NOT NULL DEFAULT 0" if table == "delivery_history_daily" else ""
        op.execute(f"""CREATE TABLE {table} (
            bot_id BIGINT NOT NULL, channel_id BIGINT NOT NULL, version_id BIGINT NOT NULL,
            day DATE NOT NULL, status VARCHAR(16) NOT NULL, count BIGINT NOT NULL CHECK(count>=0)
            {extra}, PRIMARY KEY(bot_id,channel_id,version_id,day,status))""")
        op.execute(f"CREATE INDEX ix_{table}_day ON {table}(day)")
    op.execute("ALTER TABLE flow_delivery ADD COLUMN retention_expired_window BOOLEAN NOT NULL DEFAULT false")
    op.execute("""CREATE TABLE legacy_history_daily (
        bot_id BIGINT NOT NULL,source_kind VARCHAR(32) NOT NULL,day DATE NOT NULL,status VARCHAR(16) NOT NULL,
        count BIGINT NOT NULL CHECK(count>=0),PRIMARY KEY(bot_id,source_kind,day,status))""")
    op.execute("""CREATE TABLE flow_receipt (
        bot_id BIGINT NOT NULL,event_key VARCHAR(128) NOT NULL,source_id BIGINT NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,PRIMARY KEY(bot_id,event_key))""")
    op.execute("""CREATE TABLE inbox_receipt (
        source_key VARCHAR(96) NOT NULL,update_id BIGINT NOT NULL,expires_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY(source_key,update_id))""")
    op.execute("""CREATE TABLE job_receipt (
        dedupe_key VARCHAR(128) PRIMARY KEY,source_kind VARCHAR(32) NOT NULL,source_id BIGINT NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL)""")
    op.execute("CREATE UNIQUE INDEX ix_job_receipt_source ON job_receipt(source_kind,source_id)")
    for table in ("flow_receipt", "inbox_receipt", "job_receipt"):
        op.execute(f"CREATE INDEX ix_{table}_expires_at ON {table}(expires_at)")
    # Reuse the scheduler trigger, preserving routing and its indexed DELETE path.
    op.execute("""DO $migration$ DECLARE ddl text; BEGIN
        ddl := pg_get_functiondef('gramly_sync_delivery_job()'::regprocedure);
        IF position('job_lane := CASE' IN ddl)=0 THEN
            RAISE EXCEPTION 'Unexpected delivery scheduler trigger';
        END IF;
        IF position('source_kind=TG_TABLE_NAME::text COLLATE "default" AND source_id=OLD.id' IN ddl)=0 THEN
            RAISE EXCEPTION 'Unexpected scheduler DELETE predicate';
        END IF;
        ddl := replace(ddl,
          'source_kind=TG_TABLE_NAME::text COLLATE "default" AND source_id=OLD.id',
          $predicate$source_kind=TG_TABLE_NAME::text COLLATE "default" AND source_id=OLD.id AND status NOT IN ('completed','failed','cancelled')$predicate$);
        ddl := replace(ddl, $old$IF TG_OP = 'DELETE' THEN$old$,
          $new$PERFORM pg_advisory_xact_lock(hashtextextended('job:' || TG_TABLE_NAME::text || ':' || CASE WHEN TG_OP='DELETE' THEN OLD.id ELSE NEW.id END::text,0));
          IF TG_OP = 'DELETE' THEN$new$);
        EXECUTE replace(ddl, 'job_lane := CASE',
          'IF EXISTS (SELECT 1 FROM job_receipt WHERE source_kind=TG_TABLE_NAME::text COLLATE "default" AND source_id=NEW.id AND expires_at>now()) THEN RETURN NEW; END IF;
          job_lane := CASE');
    END $migration$""")
    # Sent URLs must outlive the detailed chain and transient contact record.
    for column, target in (("contact_id", "contact"), ("flow_delivery_id", "flow_delivery")):
        op.execute(f"ALTER TABLE ad_impression ALTER COLUMN {column} DROP NOT NULL")
        op.execute(f"ALTER TABLE ad_impression DROP CONSTRAINT ad_impression_{column}_fkey")
        op.execute(f"ALTER TABLE ad_impression ADD CONSTRAINT ad_impression_{column}_fkey FOREIGN KEY ({column}) REFERENCES {target}(id) ON DELETE SET NULL NOT VALID")
    with op.get_context().autocommit_block():
        for column in ("contact_id", "flow_delivery_id"):
            op.execute(f"ALTER TABLE ad_impression VALIDATE CONSTRAINT ad_impression_{column}_fkey")
        for name, table, columns, predicate in (
            ("ix_inbox_completed_retention", "inbox_event", "(coalesce(processed_at,received_at)),id", "status='completed'"),
            ("ix_job_terminal_retention", "delivery_job", "updated_at,id", "status IN ('completed','failed','cancelled')"),
            ("ix_contact_transient_retention", "contact", "last_seen_at,id", "NOT bot_started AND personal_dialog_started_at IS NULL AND consent_status='none' AND consented_at IS NULL AND unsubscribed_at IS NULL"),
            ("ix_flow_terminal_retention", "flow_delivery", "(coalesce(completed_at,created_at)),id", "status IN ('completed','partial','failed','cancelled','unreachable')"),
        ):
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table}({columns}) WHERE {predicate}")


def downgrade() -> None:
    # Refuse to destroy the only remaining history or reconnect deleted records.
    op.execute("""DO $$ BEGIN
        IF EXISTS(SELECT 1 FROM delivery_history_daily LIMIT 1)
           OR EXISTS(SELECT 1 FROM delivery_operation_history_daily LIMIT 1)
           OR EXISTS(SELECT 1 FROM contact_registry LIMIT 1)
           OR EXISTS(SELECT 1 FROM legacy_history_daily LIMIT 1)
           OR EXISTS(SELECT 1 FROM flow_receipt LIMIT 1)
           OR EXISTS(SELECT 1 FROM inbox_receipt LIMIT 1)
           OR EXISTS(SELECT 1 FROM job_receipt LIMIT 1)
           OR EXISTS(SELECT 1 FROM ad_impression WHERE contact_id IS NULL OR flow_delivery_id IS NULL LIMIT 1)
        THEN RAISE EXCEPTION 'Retention history cannot be discarded after cleanup'; END IF;
    END $$""")
    with op.get_context().autocommit_block():
        for name in ("ix_inbox_completed_retention", "ix_job_terminal_retention", "ix_contact_transient_retention", "ix_flow_terminal_retention"):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
    for column, target in (("contact_id", "contact"), ("flow_delivery_id", "flow_delivery")):
        op.execute(f"ALTER TABLE ad_impression DROP CONSTRAINT ad_impression_{column}_fkey")
        op.execute(f"ALTER TABLE ad_impression ALTER COLUMN {column} SET NOT NULL")
        op.execute(f"ALTER TABLE ad_impression ADD CONSTRAINT ad_impression_{column}_fkey FOREIGN KEY ({column}) REFERENCES {target}(id) ON DELETE CASCADE")
    op.execute("""DO $migration$ DECLARE ddl text; BEGIN
        ddl := pg_get_functiondef('gramly_sync_delivery_job()'::regprocedure);
        ddl := replace(ddl,
          $predicate$source_kind=TG_TABLE_NAME::text COLLATE "default" AND source_id=OLD.id AND status NOT IN ('completed','failed','cancelled')$predicate$,
          'source_kind=TG_TABLE_NAME::text COLLATE "default" AND source_id=OLD.id');
        ddl := replace(ddl, $old$PERFORM pg_advisory_xact_lock(hashtextextended('job:' || TG_TABLE_NAME::text || ':' || CASE WHEN TG_OP='DELETE' THEN OLD.id ELSE NEW.id END::text,0));$old$, '');
        EXECUTE replace(ddl,
          'IF EXISTS (SELECT 1 FROM job_receipt WHERE source_kind=TG_TABLE_NAME::text COLLATE "default" AND source_id=NEW.id AND expires_at>now()) THEN RETURN NEW; END IF;', '');
    END $migration$""")
    op.execute("ALTER TABLE flow_delivery DROP COLUMN retention_expired_window")
    op.execute("DROP TABLE job_receipt,inbox_receipt,flow_receipt,legacy_history_daily,delivery_operation_history_daily,delivery_history_daily,contact_registry_state,contact_registry_counter,contact_registry")
