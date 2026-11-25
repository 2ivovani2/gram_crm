"""Independent Circles referral liabilities and incremental analytics."""
from alembic import op

revision = "0021_circles_referrals"
down_revision = "0020_interface_transport"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.execute("""
CREATE TABLE circles_referral_wallet (
	customer_id BIGINT NOT NULL, 
	pending BIGINT NOT NULL, 
	balance BIGINT NOT NULL, 
	reserved BIGINT NOT NULL, 
	paid BIGINT NOT NULL, 
	revision INTEGER NOT NULL, 
	PRIMARY KEY (customer_id), 
	CONSTRAINT circles_referral_wallet_amounts CHECK (pending >= 0 AND reserved >= 0 AND paid >= 0), 
	FOREIGN KEY(customer_id) REFERENCES circles_customer (id)
)
""")
    op.execute("""
CREATE TABLE circles_referral_sale (
	order_id VARCHAR(36) NOT NULL, 
	customer_id BIGINT NOT NULL, 
	inviter_id BIGINT, 
	is_test BOOLEAN NOT NULL, 
	provider VARCHAR(24) NOT NULL, 
	currency VARCHAR(3) NOT NULL, 
	base_amount BIGINT NOT NULL, 
	stars_rate VARCHAR(32) NOT NULL, 
	policy_version VARCHAR(64) NOT NULL, 
	paid_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	hold_until TIMESTAMP WITH TIME ZONE NOT NULL, 
	due_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	stage VARCHAR(16) NOT NULL, 
	valuation JSONB, 
	base_micro BIGINT, 
	commission_micro BIGINT, 
	refunded_amount BIGINT NOT NULL, 
	applied_refund BIGINT NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (order_id), 
	CONSTRAINT circles_referral_sale_amounts CHECK (base_amount > 0 AND refunded_amount BETWEEN 0 AND base_amount), 
	FOREIGN KEY(order_id) REFERENCES circles_order (id), 
	FOREIGN KEY(customer_id) REFERENCES circles_customer (id), 
	FOREIGN KEY(inviter_id) REFERENCES circles_customer (id)
)
""")
    op.execute('CREATE INDEX circles_referral_sale_buyer ON circles_referral_sale (customer_id, paid_at)')
    op.execute('CREATE INDEX circles_referral_sale_due ON circles_referral_sale (due_at, order_id)')
    op.execute('CREATE INDEX circles_referral_sale_inviter ON circles_referral_sale (inviter_id, paid_at)')
    op.execute("CREATE INDEX circles_referral_sale_pending_inviter ON circles_referral_sale (inviter_id, order_id) WHERE stage = 'valuation'")
    op.execute('CREATE INDEX circles_referral_sale_valuation ON circles_referral_sale (is_test, stage, order_id)')
    op.execute("""
CREATE TABLE circles_referral_payout (
	id VARCHAR(32) NOT NULL, 
	customer_id BIGINT NOT NULL, 
	is_test BOOLEAN NOT NULL, 
	amount_micro BIGINT NOT NULL, 
	address_ciphertext TEXT NOT NULL, 
	quote JSONB NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	revision INTEGER NOT NULL, 
	tx_hash VARCHAR(64), 
	network_fee_micro BIGINT NOT NULL, 
	reason VARCHAR(512) NOT NULL, 
	actor VARCHAR(128) NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT circles_referral_payout_amounts CHECK (amount_micro > 0 AND network_fee_micro >= 0), 
	CONSTRAINT circles_referral_payout_states CHECK (status IN ('requested','processing','review','paid','rejected','cancelled')), 
	FOREIGN KEY(customer_id) REFERENCES circles_customer (id)
)
""")
    op.execute("CREATE UNIQUE INDEX circles_referral_payout_active ON circles_referral_payout (customer_id) WHERE status IN ('requested','processing','review')")
    op.execute('CREATE INDEX circles_referral_payout_history ON circles_referral_payout (customer_id, created_at)')
    op.execute('CREATE INDEX circles_referral_payout_status ON circles_referral_payout (is_test, status, created_at)')
    op.execute('CREATE UNIQUE INDEX circles_referral_payout_tx ON circles_referral_payout (is_test, tx_hash) WHERE tx_hash IS NOT NULL')
    op.execute("""
CREATE TABLE circles_referral_entry (
	id BIGSERIAL NOT NULL, 
	key VARCHAR(160) NOT NULL, 
	customer_id BIGINT, 
	is_test BOOLEAN NOT NULL, 
	kind VARCHAR(24) NOT NULL, 
	order_id VARCHAR(36), 
	payout_id VARCHAR(32), 
	pending_delta BIGINT NOT NULL, 
	balance_delta BIGINT NOT NULL, 
	reserved_delta BIGINT NOT NULL, 
	paid_delta BIGINT NOT NULL, 
	metrics JSONB NOT NULL, 
	actor VARCHAR(128) NOT NULL, 
	at TIMESTAMP WITH TIME ZONE NOT NULL, 
	reported_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (id), 
	UNIQUE (key), 
	FOREIGN KEY(customer_id) REFERENCES circles_customer (id), 
	FOREIGN KEY(order_id) REFERENCES circles_order (id), 
	FOREIGN KEY(payout_id) REFERENCES circles_referral_payout (id)
)
""")
    op.execute('CREATE INDEX circles_referral_entry_customer ON circles_referral_entry (customer_id, id)')
    op.execute('CREATE INDEX circles_referral_entry_realm ON circles_referral_entry (is_test, id)')
    op.execute("""
CREATE TABLE circles_referral_rate (
	is_test BOOLEAN NOT NULL, 
	values JSONB NOT NULL, 
	source_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (is_test)
)
""")
    op.execute("""
CREATE TABLE circles_referral_day (
	is_test BOOLEAN NOT NULL, 
	day DATE NOT NULL, 
	metrics JSONB NOT NULL, 
	PRIMARY KEY (is_test, day)
)
""")
    op.execute("""
CREATE TABLE circles_referral_total (
	is_test BOOLEAN NOT NULL, 
	metrics JSONB NOT NULL, 
	source_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (is_test)
)
""")
    op.execute("""
CREATE TABLE circles_referral_participant (
	customer_id BIGINT NOT NULL, 
	inviter_id BIGINT NOT NULL, 
	is_test BOOLEAN NOT NULL, 
	joined_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	first_paid_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (customer_id), 
	FOREIGN KEY(customer_id) REFERENCES circles_customer (id), 
	FOREIGN KEY(inviter_id) REFERENCES circles_customer (id)
)
""")


def downgrade():
    raise RuntimeError("Preserve referral liabilities, payout history and compatible financial tables")
