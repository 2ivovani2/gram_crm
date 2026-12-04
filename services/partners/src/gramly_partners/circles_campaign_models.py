"""Durable optional marketing; separate from payment and reward delivery."""
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, utcnow


class CampaignPolicy(Base):
    __tablename__ = 'circles_campaign_policy'
    id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool] = mapped_column(default=False)
    new_tasks: Mapped[bool] = mapped_column(default=True)
    new_clips: Mapped[bool] = mapped_column(default=True)
    recurring: Mapped[bool] = mapped_column(default=True)
    activated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    scan_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recipient_cursor: Mapped[int] = mapped_column(BigInteger, default=0)
    reconcile_cursor: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))


class CampaignTemplate(Base):
    __tablename__ = 'circles_campaign_template'
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    message: Mapped[str] = mapped_column(Text)
    rich_text: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    enabled: Mapped[bool] = mapped_column(default=True)


class Campaign(Base):
    __tablename__ = 'circles_campaign'
    __table_args__ = (Index('circles_campaign_ready', 'interface_bot_id', 'is_test', 'ready_at', 'id'),
        Index('circles_campaign_promotion', 'promotion_id', text('id DESC'), postgresql_where=text('promotion_id IS NOT NULL')),
        Index('circles_campaign_news_scan', 'interface_bot_id', 'is_test', 'created_at', 'id',
              postgresql_where=text("kind IN ('task','clip') AND NOT scan_complete")),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    interface_bot_id: Mapped[int] = mapped_column(BigInteger)
    is_test: Mapped[bool]
    kind: Mapped[str] = mapped_column(String(16))
    promotion_id: Mapped[int | None] = mapped_column(ForeignKey('circles_promotion.id'))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    ready_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recipient_cursor: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text('0'))
    scan_complete: Mapped[bool] = mapped_column(default=False, server_default=text('false'))


class CampaignPublication(Base):
    __tablename__ = 'circles_campaign_publication'
    __table_args__ = (UniqueConstraint('interface_bot_id', 'is_test', 'kind', 'resource_id'),
                     Index('circles_campaign_publication_campaign', 'campaign_id', 'resource_id'))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    interface_bot_id: Mapped[int] = mapped_column(BigInteger)
    is_test: Mapped[bool]
    kind: Mapped[str] = mapped_column(String(16))
    resource_id: Mapped[int] = mapped_column(BigInteger)
    campaign_id: Mapped[int] = mapped_column(ForeignKey('circles_campaign.id'))


class CampaignRecipient(Base):
    __tablename__ = 'circles_campaign_recipient'
    __table_args__ = (
        UniqueConstraint('campaign_id', 'customer_id'),
        Index('circles_campaign_recipient_waiting', 'customer_id', 'interface_bot_id', unique=True,
              postgresql_where=text("status IN ('queued','sending')")),
        Index('circles_campaign_recipient_customer_attempt', 'customer_id', 'attempted_at'),
        Index('circles_campaign_recipient_campaign', 'campaign_id', 'id'),
        Index('circles_campaign_recipient_scheduled', 'interface_bot_id', 'is_test', 'campaign_id', 'id',
              postgresql_where=text("status = 'scheduled'")),
        CheckConstraint("status IN ('scheduled','queued','sending','sent','unknown','error','cancelled')", name='circles_campaign_recipient_status'),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey('circles_campaign.id'))
    customer_id: Mapped[int] = mapped_column(ForeignKey('circles_customer.id'))
    interface_bot_id: Mapped[int] = mapped_column(BigInteger)
    is_test: Mapped[bool]
    template_id: Mapped[int] = mapped_column(ForeignKey('circles_campaign_template.id'))
    outbox_id: Mapped[int | None] = mapped_column(ForeignKey('partners_outbox.id', ondelete='SET NULL'), unique=True)
    target: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default='queued')
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    clicked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_clicked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CampaignAttempt(Base):
    __tablename__ = 'circles_campaign_attempt'
    __table_args__ = (Index('circles_campaign_attempt_customer_at', 'customer_id', 'at'),
        Index('circles_campaign_attempt_recurring', 'customer_id', 'at',
              postgresql_where=text('is_recurring')),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    recipient_id: Mapped[int] = mapped_column(ForeignKey('circles_campaign_recipient.id'))
    customer_id: Mapped[int] = mapped_column(ForeignKey('circles_customer.id'))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    is_recurring: Mapped[bool] = mapped_column(default=True, server_default=text('true'))


class CampaignAttribution(Base):
    __tablename__ = 'circles_campaign_attribution'
    __table_args__ = (Index('circles_campaign_attribution_recipient', 'recipient_id', 'order_id'),)
    order_id: Mapped[str] = mapped_column(ForeignKey('circles_order.id'), primary_key=True)
    recipient_id: Mapped[int] = mapped_column(ForeignKey('circles_campaign_recipient.id'))
    clicked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CampaignChange(Base):
    __tablename__ = 'circles_campaign_change'
    __table_args__ = (Index('circles_campaign_change_scope', 'interface_bot_id', 'is_test', 'id'),
                     Index('circles_campaign_change_recipient_at', 'recipient_id', 'at'),
                     Index('circles_campaign_change_pending', 'id',
                           postgresql_where=text('processed_at IS NULL')))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    interface_bot_id: Mapped[int] = mapped_column(BigInteger)
    is_test: Mapped[bool]
    campaign_id: Mapped[int] = mapped_column(ForeignKey('circles_campaign.id'))
    recipient_id: Mapped[int] = mapped_column(ForeignKey('circles_campaign_recipient.id'))
    event: Mapped[str] = mapped_column(String(24))
    data: Mapped[dict] = mapped_column(JSONB, default=dict)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
