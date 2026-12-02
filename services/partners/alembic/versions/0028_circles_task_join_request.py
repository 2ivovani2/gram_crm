"""Remember authenticated subscription requests without Telegram profiles."""
from alembic import op

revision = '0028_circles_task_join_request'
down_revision = '0027_circles_news_lane'
branch_labels = depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout='250ms'")
    op.execute('''CREATE TABLE circles_task_join_request (
        interface_bot_id BIGINT NOT NULL,
        is_test BOOLEAN NOT NULL,
        channel_id BIGINT NOT NULL,
        customer_id BIGINT NOT NULL REFERENCES circles_customer(id),
        requested_at TIMESTAMP WITH TIME ZONE NOT NULL,
        received_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY(interface_bot_id,is_test,channel_id,customer_id)
    )''')


def downgrade():
    raise RuntimeError('Preserve subscription request proofs; roll back the application instead')
