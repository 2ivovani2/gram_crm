"""Reserve built-in notice IDs without rewinding existing template identifiers."""
from alembic import op

revision = "0031_circles_template_sequence"
down_revision = "0030_circles_promotions"
branch_labels = depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='50ms'")
    op.execute("LOCK TABLE circles_campaign_template IN SHARE ROW EXCLUSIVE MODE")
    op.execute("ALTER SEQUENCE circles_campaign_template_id_seq START WITH 13")
    op.execute("""SELECT setval('circles_campaign_template_id_seq', GREATEST(12,
        (SELECT last_value FROM circles_campaign_template_id_seq),
        COALESCE((SELECT max(id) FROM circles_campaign_template), 0)), true)""")


def downgrade():
    # Existing templates and their references must never receive reused IDs.
    pass
