"""Permanent USDT wallet, journal and renewal consent."""
from alembic import op

revision = "0063_usdt_wallet"
down_revision = "0062_private_link_replacement"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE payment DROP CONSTRAINT ck_payment_provider")
    op.execute("ALTER TABLE payment ADD CONSTRAINT ck_payment_provider CHECK (provider IN ('crypto_pay','telegram_stars','manual','wallet'))")
    op.execute("ALTER TABLE subscription DROP CONSTRAINT ck_subscription_source")
    op.execute("ALTER TABLE subscription ADD CONSTRAINT ck_subscription_source CHECK (source IN ('free','crypto_pay','telegram_stars','manual','wallet'))")
    statements = """CREATE TABLE wallet_account (
        owner_id bigint PRIMARY KEY REFERENCES owner(id) ON DELETE RESTRICT,
        balance numeric(18,2) NOT NULL DEFAULT 0 CONSTRAINT ck_wallet_nonnegative CHECK (balance >= 0));
    CREATE TABLE wallet_operation (
        id uuid PRIMARY KEY, owner_id bigint NOT NULL REFERENCES wallet_account(owner_id) ON DELETE RESTRICT,
        idempotency_key varchar(128) NOT NULL, kind varchar(24) NOT NULL,
        amount numeric(18,2) NOT NULL, status varchar(16) NOT NULL DEFAULT 'pending',
        description varchar(255) NOT NULL DEFAULT '', invoice_id varchar(128) UNIQUE,
        invoice_url varchar(1024) NOT NULL DEFAULT '', payment_id bigint UNIQUE REFERENCES payment(id) ON DELETE RESTRICT,
        snapshot jsonb NOT NULL DEFAULT '{}', activation varchar(16) NOT NULL DEFAULT '', error varchar(128) NOT NULL DEFAULT '',
        created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz, checked_at timestamptz,
        CONSTRAINT uq_wallet_operation_key UNIQUE(owner_id,idempotency_key),
        CONSTRAINT ck_wallet_operation_kind CHECK(kind IN ('top_up','subscription_charge','service_charge','admin_adjustment','refund','reversal')),
        CONSTRAINT ck_wallet_operation_status CHECK(status IN ('pending','succeeded','failed','reversed')));
    CREATE INDEX ix_wallet_topup_pending ON wallet_operation(checked_at,created_at) WHERE kind = 'top_up' AND status = 'pending';
    CREATE INDEX ix_wallet_activation_pending ON wallet_operation(created_at) WHERE activation = 'pending' AND status = 'succeeded';
    CREATE INDEX ix_wallet_charge_pending ON wallet_operation(expires_at) WHERE kind = 'subscription_charge' AND status = 'pending';
    CREATE INDEX ix_wallet_history ON wallet_operation(owner_id,created_at,id);
    CREATE INDEX ix_wallet_operation_expires_at ON wallet_operation(expires_at);
    CREATE INDEX ix_wallet_operation_checked_at ON wallet_operation(checked_at);
    CREATE TABLE wallet_entry (
        id bigserial PRIMARY KEY, operation_id uuid NOT NULL UNIQUE REFERENCES wallet_operation(id) ON DELETE RESTRICT,
        owner_id bigint NOT NULL REFERENCES wallet_account(owner_id) ON DELETE RESTRICT,
        amount numeric(18,2) NOT NULL, before_balance numeric(18,2) NOT NULL, after_balance numeric(18,2) NOT NULL,
        actor varchar(150) NOT NULL DEFAULT '', reason varchar(500) NOT NULL DEFAULT '', created_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT ck_wallet_entry_balance CHECK(after_balance = before_balance + amount AND after_balance >= 0 AND amount <> 0));
    CREATE INDEX ix_wallet_entry_owner_id ON wallet_entry(owner_id);
    CREATE TABLE wallet_renewal (
        owner_id bigint NOT NULL REFERENCES wallet_account(owner_id) ON DELETE RESTRICT, offer varchar(24) NOT NULL,
        months integer NOT NULL, enabled boolean NOT NULL DEFAULT true, period_end timestamptz NOT NULL,
        deadline timestamptz NOT NULL, next_attempt timestamptz, attempts integer NOT NULL DEFAULT 0,
        last_state varchar(24) NOT NULL DEFAULT 'scheduled', PRIMARY KEY(owner_id,offer));
    CREATE INDEX ix_wallet_renewal_next_attempt ON wallet_renewal(next_attempt);
    CREATE TABLE wallet_consent (
        id bigserial PRIMARY KEY, owner_id bigint NOT NULL REFERENCES wallet_account(owner_id) ON DELETE RESTRICT,
        offer varchar(24) NOT NULL, enabled boolean NOT NULL, source varchar(128) NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now());
    CREATE INDEX ix_wallet_consent_owner_id ON wallet_consent(owner_id);
    CREATE FUNCTION protect_wallet_journal() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'Wallet financial records are immutable'; END $$;
    CREATE TRIGGER wallet_entry_immutable BEFORE UPDATE OR DELETE ON wallet_entry FOR EACH ROW EXECUTE FUNCTION protect_wallet_journal();
    CREATE TRIGGER wallet_consent_immutable BEFORE UPDATE OR DELETE ON wallet_consent FOR EACH ROW EXECUTE FUNCTION protect_wallet_journal();
    CREATE TRIGGER wallet_operation_permanent BEFORE DELETE ON wallet_operation FOR EACH ROW EXECUTE FUNCTION protect_wallet_journal();
    CREATE TRIGGER wallet_entry_no_truncate BEFORE TRUNCATE ON wallet_entry FOR EACH STATEMENT EXECUTE FUNCTION protect_wallet_journal();
    CREATE TRIGGER wallet_consent_no_truncate BEFORE TRUNCATE ON wallet_consent FOR EACH STATEMENT EXECUTE FUNCTION protect_wallet_journal();
    CREATE TRIGGER wallet_operation_no_truncate BEFORE TRUNCATE ON wallet_operation FOR EACH STATEMENT EXECUTE FUNCTION protect_wallet_journal();
    """
    tables, triggers = statements.split("    CREATE FUNCTION", 1)
    for statement in tables.split(";"):
        if statement.strip():
            op.execute(statement)
    function, triggers = ("CREATE FUNCTION" + triggers).split("$$;", 1)
    op.execute(function + "$$;")
    for statement in triggers.split(";"):
        if statement.strip():
            op.execute(statement)


def downgrade() -> None:
    # Financial history must never be discarded by an application rollback.
    raise RuntimeError("USDT financial records require a forward-only migration")
