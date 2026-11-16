"""Publish the new view tariffs and retain processed video metadata."""

import sqlalchemy as sa

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("partners_media", sa.Column("duration_seconds", sa.Float()))
    op.add_column("partners_media", sa.Column("was_trimmed", sa.Boolean()))
    op.drop_constraint("circles_pack_catalog_check", "circles_pack", type_="check")
    op.create_check_constraint("circles_pack_catalog_check", "circles_pack",
        "kind IN ('views','reveals') AND units > 0 AND (price_cents IS NULL OR price_cents > 0) "
        "AND (NOT published OR price_cents IS NOT NULL)")
    op.execute("UPDATE circles_pack SET published = false WHERE kind = 'views' AND units NOT IN (10,20,100,1000)")
    op.execute("""
        INSERT INTO circles_pack (kind, units, price_cents, published)
        VALUES ('views',10,25,true), ('views',20,40,true), ('views',100,130,true), ('views',1000,1290,true)
        ON CONFLICT (kind, units) DO UPDATE SET price_cents = EXCLUDED.price_cents, published = true
    """)


def downgrade():
    # Keep order references intact. Older deployments can run on the expanded schema.
    raise RuntimeError("Use an application rollback to preserve view packs and payment history")
