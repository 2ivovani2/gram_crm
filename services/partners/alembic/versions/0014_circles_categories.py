"""Manage storefront categories while preserving existing author assignments."""
import sqlalchemy as sa

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.create_table("circles_category",
        sa.Column("id", sa.String(8), primary_key=True),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="100"))
    op.create_index("circles_category_name_unique", "circles_category", [sa.text("lower(name)")], unique=True)
    op.bulk_insert(sa.table("circles_category", sa.column("id"), sa.column("name"), sa.column("sort_order")), [
        {"id": "female", "name": "Женская", "sort_order": 0},
        {"id": "male", "name": "Мужская", "sort_order": 1},
        {"id": "alt", "name": "Альтушки", "sort_order": 2},
    ])
    op.drop_constraint("circles_author_gender_check", "circles_author", type_="check")
    op.create_foreign_key("circles_author_category_fk", "circles_author", "circles_category", ["gender"], ["id"])


def downgrade():
    raise RuntimeError("Preserve category assignments. Roll back application images without downgrading the schema.")
