"""Prepaid Business offers and independent weekly private service."""
from alembic import op

revision = "0055_private_subscriptions"
down_revision = "0054_bot_audience_captcha"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='1s'")
    op.execute("SET LOCAL statement_timeout='2s'")
    op.execute("ALTER TABLE payment ADD COLUMN offer varchar(24) NOT NULL DEFAULT 'business', "
               "ADD COLUMN purchase_snapshot jsonb NOT NULL DEFAULT '{}'::jsonb")
    op.execute("""CREATE TABLE private_subscription (
        owner_id bigint PRIMARY KEY REFERENCES owner(id) ON DELETE CASCADE,
        manager_owner_id bigint NOT NULL REFERENCES owner(id) ON DELETE RESTRICT,
        last_payment_id bigint NOT NULL REFERENCES payment(id) ON DELETE RESTRICT,
        starts_at timestamptz NOT NULL, ends_at timestamptz NOT NULL,
        renewal_enabled boolean NOT NULL DEFAULT true, revision integer NOT NULL DEFAULT 1,
        notice_due_at timestamptz, reminder_sent_at timestamptz, expiry_notified_at timestamptz,
        payment_check_pending boolean NOT NULL DEFAULT false,
        lease_owner varchar(64), lease_expires_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT ck_private_subscription_period CHECK (ends_at > starts_at))""")
    op.execute("CREATE INDEX ix_private_subscription_notice ON private_subscription (notice_due_at, lease_expires_at)")
    op.execute("CREATE INDEX ix_private_subscription_access ON private_subscription (ends_at, owner_id)")
    op.execute("""CREATE TABLE stars_renewal_cancellation (
        charge_id varchar(128) PRIMARY KEY, owner_id bigint NOT NULL REFERENCES owner(id) ON DELETE CASCADE,
        status varchar(16) NOT NULL DEFAULT 'pending', attempts integer NOT NULL DEFAULT 0,
        due_at timestamptz NOT NULL, lease_owner varchar(64), lease_expires_at timestamptz,
        last_error varchar(64) NOT NULL DEFAULT '')""")
    op.execute("CREATE INDEX ix_stars_renewal_cancellation_owner_id ON stars_renewal_cancellation (owner_id)")
    op.execute("CREATE INDEX ix_stars_renewal_cancellation_due ON stars_renewal_cancellation (status, due_at, lease_expires_at)")
    op.execute("""INSERT INTO feature_flag (key,enabled,config,description)
        VALUES ('private_weekly_checkout',false,'{}','Weekly private service checkout')
        ON CONFLICT (key) DO NOTHING""")

    with op.get_context().autocommit_block():
        op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_owner_notification_private_subject ON owner_notification ((payload->>'subject_owner_id'),id DESC) WHERE dedupe_key LIKE 'private-%'")


def downgrade() -> None:
    raise RuntimeError("Financial history is retained; disable the offer instead of dropping paid periods")
