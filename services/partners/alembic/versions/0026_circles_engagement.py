"""Subscription tasks and bounded marketing; preserve balances and histories."""
from alembic import op

revision = "0026_circles_engagement"
down_revision = "0025_circles_workspace"
branch_labels = depends_on = None

def upgrade():
    op.execute("SET LOCAL lock_timeout = '250ms'")
    op.execute('ALTER TABLE circles_task ADD COLUMN is_test BOOLEAN NOT NULL DEFAULT false')
    op.execute('ALTER TABLE circles_task ADD COLUMN channel_id BIGINT')
    op.execute('ALTER TABLE circles_task ADD COLUMN channel_url VARCHAR(512)')
    op.execute('ALTER TABLE circles_task ADD COLUMN channel_bot_id BIGINT')
    op.execute("ALTER TABLE circles_task ADD COLUMN channel_check_status VARCHAR(24) NOT NULL DEFAULT 'unknown'")
    op.execute('ALTER TABLE circles_task ADD COLUMN channel_checked_at TIMESTAMPTZ')
    op.execute('ALTER TABLE circles_task ADD COLUMN revision INTEGER NOT NULL DEFAULT 1')
    op.execute('ALTER TABLE circles_task ADD COLUMN first_published_at TIMESTAMPTZ')
    op.execute("ALTER TABLE circles_task DROP CONSTRAINT circles_task_reward_check")
    op.execute("ALTER TABLE circles_task ADD CONSTRAINT circles_task_reward_check CHECK (kind IN ('clips','streak','invite','channel') AND target > 0 AND reward_kind IN ('views','reveals') AND (reward IS NULL OR reward > 0) AND (NOT published OR reward IS NOT NULL) AND (kind <> 'channel' OR (channel_id IS NOT NULL AND reward_kind = 'views' AND target = 1)))")
    op.execute("CREATE INDEX circles_task_channels ON circles_task (is_test, channel_id, published)")
    op.execute('\nCREATE TABLE circles_campaign (\n\tid BIGSERIAL NOT NULL, \n\tinterface_bot_id BIGINT NOT NULL, \n\tis_test BOOLEAN NOT NULL, \n\tkind VARCHAR(16) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tready_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id)\n)\n\n')
    op.execute('CREATE INDEX circles_campaign_ready ON circles_campaign (interface_bot_id, is_test, ready_at, id)')
    op.execute('\nCREATE TABLE circles_campaign_policy (\n\tid SERIAL NOT NULL, \n\tenabled BOOLEAN NOT NULL, \n\tnew_tasks BOOLEAN NOT NULL, \n\tnew_clips BOOLEAN NOT NULL, \n\trecurring BOOLEAN NOT NULL, \n\tactivated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tscan_due_at TIMESTAMP WITH TIME ZONE, \n\tnext_attempt_at TIMESTAMP WITH TIME ZONE, \n\trecipient_cursor BIGINT NOT NULL, \n\treconcile_cursor BIGINT DEFAULT 0 NOT NULL, \n\tPRIMARY KEY (id)\n)\n\n')
    op.execute('\nCREATE TABLE circles_campaign_template (\n\tid SERIAL NOT NULL, \n\tkind VARCHAR(16) NOT NULL, \n\tmessage TEXT NOT NULL, \n\trich_text JSONB, \n\tenabled BOOLEAN NOT NULL, \n\tPRIMARY KEY (id)\n)\n\n')
    op.execute('\nCREATE TABLE circles_task_channel (\n\tinterface_bot_id BIGINT NOT NULL, \n\tis_test BOOLEAN NOT NULL, \n\tchannel_id BIGINT NOT NULL, \n\ttitle VARCHAR(128) NOT NULL, \n\tusername VARCHAR(64), \n\tadmin_ready BOOLEAN NOT NULL, \n\tchecked_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (interface_bot_id, is_test, channel_id)\n)\n\n')
    op.execute('\nCREATE TABLE circles_campaign_publication (\n\tid BIGSERIAL NOT NULL, \n\tinterface_bot_id BIGINT NOT NULL, \n\tis_test BOOLEAN NOT NULL, \n\tkind VARCHAR(16) NOT NULL, \n\tresource_id BIGINT NOT NULL, \n\tcampaign_id BIGINT NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (interface_bot_id, is_test, kind, resource_id), \n\tFOREIGN KEY(campaign_id) REFERENCES circles_campaign (id)\n)\n\n')
    op.execute('CREATE INDEX circles_campaign_publication_campaign ON circles_campaign_publication (campaign_id, resource_id)')
    op.execute('\nCREATE TABLE circles_task_channel_claim (\n\tcustomer_id BIGINT NOT NULL, \n\tchannel_id BIGINT NOT NULL, \n\ttask_id INTEGER NOT NULL, \n\treward INTEGER NOT NULL, \n\tclaimed_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tanalytics_processed_at TIMESTAMP WITH TIME ZONE, \n\tPRIMARY KEY (customer_id, channel_id), \n\tCONSTRAINT circles_task_channel_claim_reward CHECK (reward > 0), \n\tFOREIGN KEY(customer_id) REFERENCES circles_customer (id), \n\tFOREIGN KEY(task_id) REFERENCES circles_task (id)\n)\n\n')
    op.execute('CREATE INDEX circles_task_channel_claim_pending ON circles_task_channel_claim (claimed_at, customer_id, channel_id) WHERE analytics_processed_at IS NULL')
    op.execute('CREATE INDEX circles_task_channel_claim_task ON circles_task_channel_claim (task_id, claimed_at)')
    op.execute("\nCREATE TABLE circles_campaign_recipient (\n\tid BIGSERIAL NOT NULL, \n\tcampaign_id BIGINT NOT NULL, \n\tcustomer_id BIGINT NOT NULL, \n\tinterface_bot_id BIGINT NOT NULL, \n\tis_test BOOLEAN NOT NULL, \n\ttemplate_id INTEGER NOT NULL, \n\toutbox_id INTEGER, \n\ttarget VARCHAR(64) NOT NULL, \n\tstatus VARCHAR(16) NOT NULL, \n\tattempted_at TIMESTAMP WITH TIME ZONE, \n\tsent_at TIMESTAMP WITH TIME ZONE, \n\tmessage_id BIGINT, \n\tclicked_at TIMESTAMP WITH TIME ZONE, \n\tlast_clicked_at TIMESTAMP WITH TIME ZONE, \n\terror_code VARCHAR(64), \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (campaign_id, customer_id), \n\tCONSTRAINT circles_campaign_recipient_status CHECK (status IN ('queued','sending','sent','unknown','error','cancelled')), \n\tFOREIGN KEY(campaign_id) REFERENCES circles_campaign (id), \n\tFOREIGN KEY(customer_id) REFERENCES circles_customer (id), \n\tFOREIGN KEY(template_id) REFERENCES circles_campaign_template (id), \n\tUNIQUE (outbox_id), \n\tFOREIGN KEY(outbox_id) REFERENCES partners_outbox (id) ON DELETE SET NULL\n)\n\n")
    op.execute('CREATE INDEX circles_campaign_recipient_campaign ON circles_campaign_recipient (campaign_id, id)')
    op.execute('CREATE INDEX circles_campaign_recipient_customer_attempt ON circles_campaign_recipient (customer_id, attempted_at)')
    op.execute("CREATE UNIQUE INDEX circles_campaign_recipient_waiting ON circles_campaign_recipient (customer_id, interface_bot_id) WHERE status IN ('queued','sending')")
    op.execute('\nCREATE TABLE circles_campaign_attempt (\n\tid BIGSERIAL NOT NULL, \n\trecipient_id BIGINT NOT NULL, \n\tcustomer_id BIGINT NOT NULL, \n\tat TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(recipient_id) REFERENCES circles_campaign_recipient (id), \n\tFOREIGN KEY(customer_id) REFERENCES circles_customer (id)\n)\n\n')
    op.execute('CREATE INDEX circles_campaign_attempt_customer_at ON circles_campaign_attempt (customer_id, at)')
    op.execute('\nCREATE TABLE circles_campaign_attribution (\n\torder_id VARCHAR(36) NOT NULL, \n\trecipient_id BIGINT NOT NULL, \n\tclicked_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (order_id), \n\tFOREIGN KEY(order_id) REFERENCES circles_order (id), \n\tFOREIGN KEY(recipient_id) REFERENCES circles_campaign_recipient (id)\n)\n\n')
    op.execute('CREATE INDEX circles_campaign_attribution_recipient ON circles_campaign_attribution (recipient_id, order_id)')
    op.execute('\nCREATE TABLE circles_campaign_change (\n\tid BIGSERIAL NOT NULL, \n\tat TIMESTAMP WITH TIME ZONE NOT NULL, \n\tinterface_bot_id BIGINT NOT NULL, \n\tis_test BOOLEAN NOT NULL, \n\tcampaign_id BIGINT NOT NULL, \n\trecipient_id BIGINT NOT NULL, \n\tevent VARCHAR(24) NOT NULL, \n\tdata JSONB NOT NULL, \n\tprocessed_at TIMESTAMP WITH TIME ZONE, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(campaign_id) REFERENCES circles_campaign (id), \n\tFOREIGN KEY(recipient_id) REFERENCES circles_campaign_recipient (id)\n)\n\n')
    op.execute('CREATE INDEX circles_campaign_change_pending ON circles_campaign_change (id) WHERE processed_at IS NULL')
    op.execute('CREATE INDEX circles_campaign_change_recipient_at ON circles_campaign_change (recipient_id, at)')
    op.execute('CREATE INDEX circles_campaign_change_scope ON circles_campaign_change (interface_bot_id, is_test, id)')

def downgrade():
    raise RuntimeError("Keep task awards and campaign delivery history; roll back the application instead")
