"""Keep visibility maps current while bounded retention removes history."""

from alembic import op

revision = "0061_retention_autovacuum"
down_revision = "0060_delivery_job_lease_guard"
branch_labels = None
depends_on = None

TABLES = ("delivery_operation", "delivery_job", "inbox_event", "contact")
OPTIONS = {
    "autovacuum_vacuum_scale_factor": "0.005",
    "autovacuum_vacuum_threshold": "1000",
    "autovacuum_analyze_scale_factor": "0.01",
    "autovacuum_analyze_threshold": "1000",
    "autovacuum_vacuum_cost_delay": "2",
    "autovacuum_vacuum_cost_limit": "200",
}


def upgrade() -> None:
    # The default 20% dead-row threshold leaves large history counts heap-bound.
    for table in TABLES:
        options = ",".join(f"{name}={value}" for name, value in OPTIONS.items())
        op.execute(f"ALTER TABLE {table} SET ({options})")


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} RESET ({','.join(OPTIONS)})")
