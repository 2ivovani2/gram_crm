"""Add the independent Circles storefront without rewriting partner history."""
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.execute("ALTER TABLE partners_outbox ADD COLUMN circles_notice BOOLEAN DEFAULT false NOT NULL")
    op.execute("""
    CREATE TABLE circles_author (
        id SERIAL NOT NULL,
        name VARCHAR(128) NOT NULL,
        gender VARCHAR(8) NOT NULL,
        teaser VARCHAR(256) NOT NULL,
        profile TEXT NOT NULL,
        published BOOLEAN NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT circles_author_gender_check CHECK (gender IN ('female','male'))
    )
    """)
    op.execute("""
    CREATE TABLE circles_customer (
        id BIGSERIAL NOT NULL,
        telegram_id BIGINT NOT NULL,
        is_test BOOLEAN NOT NULL,
        username VARCHAR(64) NOT NULL,
        name VARCHAR(160) NOT NULL,
        views BIGINT NOT NULL,
        reveals BIGINT NOT NULL,
        gender VARCHAR(8) NOT NULL,
        inviter_id BIGINT,
        qualified_at TIMESTAMP WITH TIME ZONE,
        visit_day DATE,
        streak INTEGER NOT NULL,
        opted_in BOOLEAN NOT NULL,
        last_activity_at TIMESTAMP WITH TIME ZONE NOT NULL,
        idle_due TIMESTAMP WITH TIME ZONE,
        daily_due TIMESTAMP WITH TIME ZONE,
        notice_revision INTEGER NOT NULL,
        PRIMARY KEY (id),
        UNIQUE (telegram_id, is_test),
        CONSTRAINT circles_customer_credit_check CHECK (views >= 0 AND reveals >= 0),
        FOREIGN KEY(inviter_id) REFERENCES circles_customer (id)
    )
    """)
    op.execute("CREATE INDEX circles_customer_daily ON circles_customer (daily_due) WHERE daily_due IS NOT NULL")
    op.execute("CREATE INDEX circles_customer_idle ON circles_customer (idle_due) WHERE idle_due IS NOT NULL")
    op.execute("CREATE INDEX ix_circles_customer_inviter_id ON circles_customer (inviter_id)")
    op.execute("""
    CREATE TABLE circles_pack (
        id SERIAL NOT NULL,
        kind VARCHAR(8) NOT NULL,
        units INTEGER NOT NULL,
        price_cents BIGINT,
        published BOOLEAN NOT NULL,
        PRIMARY KEY (id),
        UNIQUE (kind, units),
        CONSTRAINT circles_pack_catalog_check CHECK (kind IN ('views','reveals') AND units > 0 AND (kind = 'reveals' OR units IN (10,50,200,500,1000)) AND (price_cents IS NULL OR price_cents > 0) AND (NOT published OR price_cents IS NOT NULL))
    )
    """)
    op.execute("""
    CREATE TABLE circles_task (
        id SERIAL NOT NULL,
        title VARCHAR(128) NOT NULL,
        kind VARCHAR(8) NOT NULL,
        target INTEGER NOT NULL,
        reward_kind VARCHAR(8) NOT NULL,
        reward INTEGER,
        published BOOLEAN NOT NULL,
        PRIMARY KEY (id),
        CONSTRAINT circles_task_reward_check CHECK (kind IN ('clips','streak','invite') AND target > 0 AND reward_kind IN ('views','reveals') AND (reward IS NULL OR reward > 0) AND (NOT published OR reward IS NOT NULL))
    )
    """)
    op.execute("""
    CREATE TABLE circles_author_access (
        customer_id BIGINT NOT NULL,
        author_id INTEGER NOT NULL,
        PRIMARY KEY (customer_id, author_id),
        FOREIGN KEY(customer_id) REFERENCES circles_customer (id),
        FOREIGN KEY(author_id) REFERENCES circles_author (id)
    )
    """)
    op.execute("""
    CREATE TABLE circles_clip (
        id SERIAL NOT NULL,
        author_id INTEGER NOT NULL,
        media_id VARCHAR(36) NOT NULL,
        title VARCHAR(128) NOT NULL,
        sort_order INTEGER NOT NULL,
        published_at TIMESTAMP WITH TIME ZONE,
        archived_at TIMESTAMP WITH TIME ZONE,
        PRIMARY KEY (id),
        FOREIGN KEY(author_id) REFERENCES circles_author (id),
        UNIQUE (media_id),
        FOREIGN KEY(media_id) REFERENCES partners_media (id)
    )
    """)
    op.execute("CREATE INDEX circles_clip_feed ON circles_clip (published_at, sort_order, id)")
    op.execute("CREATE INDEX ix_circles_clip_author_id ON circles_clip (author_id)")
    op.execute("""
    CREATE TABLE circles_order (
        id VARCHAR(36) NOT NULL,
        customer_id BIGINT NOT NULL,
        pack_id INTEGER NOT NULL,
        kind VARCHAR(8) NOT NULL,
        units INTEGER NOT NULL,
        price_cents BIGINT NOT NULL,
        is_test BOOLEAN NOT NULL,
        status VARCHAR(24) NOT NULL,
        provider_invoice_id VARCHAR(128),
        invoice_url TEXT,
        paid_at TIMESTAMP WITH TIME ZONE,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
        due_at TIMESTAMP WITH TIME ZONE NOT NULL,
        lease_until TIMESTAMP WITH TIME ZONE,
        lease_token VARCHAR(64),
        last_error_code VARCHAR(64),
        attempts INTEGER NOT NULL,
        reconcile_offset INTEGER NOT NULL,
        PRIMARY KEY (id),
        UNIQUE (is_test, provider_invoice_id),
        CONSTRAINT circles_order_snapshot_check CHECK (kind IN ('views','reveals') AND units > 0 AND price_cents > 0),
        FOREIGN KEY(customer_id) REFERENCES circles_customer (id),
        FOREIGN KEY(pack_id) REFERENCES circles_pack (id)
    )
    """)
    op.execute("CREATE INDEX circles_order_claim ON circles_order (status, due_at)")
    op.execute("CREATE INDEX circles_order_customer ON circles_order (customer_id, created_at)")
    op.execute("""
    CREATE TABLE circles_task_claim (
        customer_id BIGINT NOT NULL,
        task_id INTEGER NOT NULL,
        reward_kind VARCHAR(8) NOT NULL,
        reward INTEGER NOT NULL,
        claimed_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (customer_id, task_id),
        FOREIGN KEY(customer_id) REFERENCES circles_customer (id),
        FOREIGN KEY(task_id) REFERENCES circles_task (id)
    )
    """)
    op.execute("""
    CREATE TABLE circles_clip_access (
        customer_id BIGINT NOT NULL,
        clip_id INTEGER NOT NULL,
        accessed_at TIMESTAMP WITH TIME ZONE NOT NULL,
        reaction INTEGER NOT NULL,
        PRIMARY KEY (customer_id, clip_id),
        CONSTRAINT circles_clip_access_reaction_check CHECK (reaction IN (-1,0,1)),
        FOREIGN KEY(customer_id) REFERENCES circles_customer (id),
        FOREIGN KEY(clip_id) REFERENCES circles_clip (id)
    )
    """)
    op.execute("CREATE INDEX circles_clip_access_reaction ON circles_clip_access (clip_id, reaction)")

    op.execute("""
        INSERT INTO circles_pack (kind, units, published)
        VALUES ('views', 10, false), ('views', 50, false), ('views', 200, false),
               ('views', 500, false), ('views', 1000, false)
    """)


def downgrade():
    raise RuntimeError("Roll back the application with storefront records and balances intact")
