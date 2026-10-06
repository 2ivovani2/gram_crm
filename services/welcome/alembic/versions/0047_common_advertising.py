"""Snapshot one optional shared advertisement after welcome chains."""
from alembic import op

revision = "0047_advertising"
down_revision = "0046_audience"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE ad_creative ADD COLUMN spec JSONB NOT NULL DEFAULT '{}'::jsonb")
    op.execute("ALTER TABLE ad_creative ADD COLUMN revision INTEGER NOT NULL DEFAULT 1 CHECK (revision > 0)")
    op.execute("ALTER TABLE ad_impression ADD COLUMN creative_revision INTEGER")
    op.execute("ALTER TABLE ad_impression ADD COLUMN links JSONB NOT NULL DEFAULT '[]'::jsonb")
    op.execute("""INSERT INTO feature_flag (key, enabled, config, description)
        VALUES ('welcome_advertising', false, jsonb_build_object('creative_id', NULL, 'revision', 0),
                'One selected message after successful Free and Business welcome chains')
        ON CONFLICT (key) DO NOTHING""")
    # Older event workers must not append weighted ads during the rolling release.
    # Already scheduled operations and historical impressions remain unchanged.
    op.execute("ALTER TABLE ad_creative ALTER COLUMN is_active SET DEFAULT false")
    op.execute("UPDATE ad_creative SET is_active = false WHERE is_active")
    op.execute("ALTER TABLE ad_creative ADD CONSTRAINT ck_ad_creative_legacy_inactive CHECK (NOT is_active)")


def downgrade() -> None:
    # Deliberately do not reactivate old advertising or erase delivery history.
    op.execute("ALTER TABLE ad_creative DROP CONSTRAINT ck_ad_creative_legacy_inactive")
    op.execute("DELETE FROM feature_flag WHERE key = 'welcome_advertising'")
    op.execute("ALTER TABLE ad_impression DROP COLUMN links, DROP COLUMN creative_revision")
    op.execute("ALTER TABLE ad_creative DROP COLUMN spec, DROP COLUMN revision")
