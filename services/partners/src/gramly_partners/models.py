from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Owner(Base):
    __tablename__ = "partners_owner"
    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    username: Mapped[str] = mapped_column(String(64), default="")
    first_name: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Program(Base):
    __tablename__ = "partners_program"
    __table_args__ = (CheckConstraint("owner_share_bps BETWEEN 0 AND 10000", name="partners_program_owner_share_bps_check"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    category_slug: Mapped[str] = mapped_column(String(64), default="adult")
    category_name: Mapped[str] = mapped_column(String(128), default="Adult 18+")
    description: Mapped[str] = mapped_column(Text, default="")
    instructions: Mapped[str] = mapped_column(Text, default="")
    is_available: Mapped[bool] = mapped_column(Boolean, default=False)
    owner_share_bps: Mapped[int] = mapped_column(Integer, default=7500)
    revision: Mapped[int] = mapped_column(Integer, default=1)


class ManagedBot(Base):
    __tablename__ = "partners_managed_bot"
    __table_args__ = (
        CheckConstraint("status IN ('connecting','active','paused','error','detaching','detached')",
                        name="partners_managed_bot_status_check"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("partners_owner.id", ondelete="RESTRICT"), index=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    username: Mapped[str] = mapped_column(String(64), default="")
    title: Mapped[str] = mapped_column(String(256), default="")
    program_id: Mapped[int] = mapped_column(ForeignKey("partners_program.id", ondelete="RESTRICT"))
    token_ciphertext: Mapped[str | None] = mapped_column(Text)
    webhook_secret: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(24), default="connecting")
    revision: Mapped[int] = mapped_column(Integer, default=1)
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProgramAssignment(Base):
    __tablename__ = "partners_program_assignment"
    __table_args__ = (Index("partners_one_active_assignment", "bot_id", unique=True,
                           postgresql_where=text("ended_at IS NULL")),)
    id: Mapped[int] = mapped_column(primary_key=True)
    bot_id: Mapped[int] = mapped_column(ForeignKey("partners_managed_bot.id", ondelete="RESTRICT"), index=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("partners_program.id", ondelete="RESTRICT"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OwnerState(Base):
    __tablename__ = "partners_owner_state"
    owner_id: Mapped[int] = mapped_column(ForeignKey("partners_owner.id", ondelete="RESTRICT"), primary_key=True)
    program_id: Mapped[int | None] = mapped_column(ForeignKey("partners_program.id", ondelete="RESTRICT"))
    step: Mapped[str] = mapped_column(String(64), default="menu")
    revision: Mapped[int] = mapped_column(Integer, default=1)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class StartEvent(Base):
    __tablename__ = "partners_start_event"
    __table_args__ = (UniqueConstraint("bot_id", "update_id"),
                     Index("partners_start_cohort", "bot_id", "occurred_at", "telegram_user_id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    bot_id: Mapped[int] = mapped_column(ForeignKey("partners_managed_bot.id", ondelete="RESTRICT"))
    instance_id: Mapped[int | None] = mapped_column(ForeignKey("partners_program_assignment.id", ondelete="RESTRICT"))
    telegram_user_id: Mapped[int] = mapped_column(BigInteger)
    update_id: Mapped[str] = mapped_column(String(128))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    is_test: Mapped[bool] = mapped_column(Boolean, default=True)


class Sale(Base):
    __tablename__ = "partners_sale"
    __table_args__ = (
        CheckConstraint("gross_cents > 0 AND (fee_cents IS NULL OR (fee_cents >= 0 AND fee_cents <= gross_cents))", name="ck_partners_sale_v3_0"),
        CheckConstraint("owner_cents >= 0 AND platform_cents >= 0", name="ck_partners_sale_v3_1"),
        CheckConstraint("gross_cents = coalesce(fee_cents, 0) + owner_cents + platform_cents", name="ck_partners_sale_v3_2"),
        Index("partners_sale_period", "bot_id", "created_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[str | None] = mapped_column(ForeignKey("partners_payment_order.id", ondelete="RESTRICT"), unique=True)
    instance_id: Mapped[int | None] = mapped_column(ForeignKey("partners_program_assignment.id", ondelete="RESTRICT"))
    bundle_id: Mapped[int | None] = mapped_column(ForeignKey("partners_catalog_item.id", ondelete="RESTRICT"))
    publication_version: Mapped[int | None] = mapped_column(Integer)
    provider: Mapped[str] = mapped_column(String(32), default="mock")
    original_currency: Mapped[str] = mapped_column(String(8), default="USD")
    original_amount: Mapped[str] = mapped_column(String(64), default="")
    valuation_kind: Mapped[str] = mapped_column(String(24), default="test")
    rate_snapshot: Mapped[dict] = mapped_column(JSONB, default=dict)
    provider_reference: Mapped[str] = mapped_column(String(128), unique=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("partners_owner.id", ondelete="RESTRICT"), index=True)
    bot_id: Mapped[int] = mapped_column(ForeignKey("partners_managed_bot.id", ondelete="RESTRICT"))
    program_id: Mapped[int] = mapped_column(ForeignKey("partners_program.id", ondelete="RESTRICT"))
    program_name: Mapped[str] = mapped_column(String(128))
    owner_share_bps: Mapped[int] = mapped_column(Integer)
    buyer_telegram_id: Mapped[int] = mapped_column(BigInteger)
    buyer_username: Mapped[str] = mapped_column(String(64), default="")
    gross_cents: Mapped[int] = mapped_column(BigInteger)
    fee_cents: Mapped[int | None] = mapped_column(BigInteger)
    owner_cents: Mapped[int] = mapped_column(BigInteger)
    platform_cents: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(24), default="confirmed")
    is_test: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PayoutRequest(Base):
    __tablename__ = "partners_payout_request"
    __table_args__ = (
        CheckConstraint("status IN ('requested','approved','processing','unknown','paid','rejected')",
                        name="ck_partners_payout_request_v3_0"),
        CheckConstraint("amount_cents > 0", name="ck_partners_payout_request_v3_1"),
        CheckConstraint("is_test OR amount_cents >= 1000", name="ck_partners_payout_request_v3_2"),
        Index("partners_payout_claim", "status", "due_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("partners_owner.id", ondelete="RESTRICT"), index=True)
    asset_amount: Mapped[str | None] = mapped_column(String(64))
    rate_snapshot: Mapped[dict] = mapped_column(JSONB, default=dict)
    recipient_telegram_id: Mapped[int | None] = mapped_column(BigInteger)
    spend_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    provider_transfer_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(64))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(24), default="requested")
    is_test: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LedgerEntry(Base):
    __tablename__ = "partners_ledger_entry"
    __table_args__ = (UniqueConstraint("sale_id", "kind"), UniqueConstraint("payout_id", "kind"),
                                  CheckConstraint("kind IN ('commission','reserve','reserve_release','payout','refund')", name="ck_partners_ledger_entry_v3_0"))
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("partners_owner.id", ondelete="RESTRICT"), index=True)
    sale_id: Mapped[int | None] = mapped_column(ForeignKey("partners_sale.id", ondelete="RESTRICT"))
    payout_id: Mapped[int | None] = mapped_column(ForeignKey("partners_payout_request.id", ondelete="RESTRICT"))
    valuation_kind: Mapped[str] = mapped_column(String(24), default="test")
    kind: Mapped[str] = mapped_column(String(24))
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    is_test: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Media(Base):
    __tablename__ = "partners_media"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    storage_key: Mapped[str] = mapped_column(String(256), unique=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    content_type: Mapped[str] = mapped_column(String(64), default="video/mp4")
    duration_seconds: Mapped[float | None]
    was_trimmed: Mapped[bool | None]
    source_media_id: Mapped[str | None] = mapped_column(ForeignKey("partners_media.id", ondelete="RESTRICT"), index=True)
    framing: Mapped[dict | None] = mapped_column(JSONB)
    uploaded_by: Mapped[str] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TelegramMedia(Base):
    __tablename__ = "partners_telegram_media"
    media_id: Mapped[str] = mapped_column(ForeignKey("partners_media.id"), primary_key=True)
    scope: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    file_id_ciphertext: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CatalogItem(Base):
    __tablename__ = "partners_catalog_item"
    __table_args__ = (CheckConstraint("state IN ('draft','published','archived','deleted')", name="ck_partners_catalog_item_v3_0"),
                     CheckConstraint("publication_version >= 1", name="ck_partners_catalog_item_v3_1"),
                     CheckConstraint("price_cents IS NULL OR price_cents > 0", name="ck_partners_catalog_item_v3_2"),
                     Index("partners_catalog_published", "program_id", "id",
                           postgresql_where=text("state = 'published'")))
    id: Mapped[int] = mapped_column(primary_key=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("partners_program.id", ondelete="RESTRICT"))
    title: Mapped[str] = mapped_column(String(256))
    description: Mapped[str] = mapped_column(Text, default="")
    publication_version: Mapped[int] = mapped_column(Integer, default=1)
    price_cents: Mapped[int | None] = mapped_column(BigInteger)
    media_id: Mapped[str] = mapped_column(ForeignKey("partners_media.id", ondelete="RESTRICT"))
    state: Mapped[str] = mapped_column(String(24), default="draft")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    revision: Mapped[int] = mapped_column(Integer, default=1)


class Faq(Base):
    __tablename__ = "partners_faq"
    id: Mapped[int] = mapped_column(primary_key=True)
    question: Mapped[str] = mapped_column(String(512))
    answer: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer, default=1)


class WebSession(Base):
    __tablename__ = "partners_web_session"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("partners_owner.id", ondelete="RESTRICT"), index=True)
    csrf_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class IdempotencyRecord(Base):
    __tablename__ = "partners_idempotency"
    scope: Mapped[str] = mapped_column(String(256), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AdminAudit(Base):
    __tablename__ = "partners_admin_audit"
    id: Mapped[int] = mapped_column(primary_key=True)
    actor: Mapped[str] = mapped_column(String(256))
    action: Mapped[str] = mapped_column(String(128))
    resource: Mapped[str] = mapped_column(String(256))
    reason: Mapped[str] = mapped_column(String(512))
    result: Mapped[str] = mapped_column(String(32), default="success")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class InboxEvent(Base):
    __tablename__ = "partners_inbox_event"
    __table_args__ = (UniqueConstraint("source_key", "update_id"),
                     Index("partners_inbox_claim", "status", "due_at"),
                     Index("partners_owner_pending_order", "actor_telegram_id", "id",
                           postgresql_where=text("source_key = 'owner' AND status IN ('pending','processing')")),
                     Index("partners_interface_pending_order", "source_key", "actor_telegram_id", "id",
                           postgresql_where=text("source_key LIKE 'owner:%' AND status IN ('pending','processing')")),
                     Index("partners_client_pending_activity", "bot_id", "actor_telegram_id", "created_at",
                           postgresql_where=text("source_key LIKE 'client:%' AND status IN ('pending','processing')")),
                     Index("partners_inbox_retention", "finished_at", "id",
                           postgresql_where=text("status = 'done'")))
    interface_bot_id: Mapped[int | None] = mapped_column(BigInteger)
    id: Mapped[int] = mapped_column(primary_key=True)
    source_key: Mapped[str] = mapped_column(String(128))
    update_id: Mapped[int] = mapped_column(BigInteger)
    actor_telegram_id: Mapped[int | None] = mapped_column(BigInteger)
    bot_id: Mapped[int | None] = mapped_column(ForeignKey("partners_managed_bot.id", ondelete="RESTRICT"))
    payload_ciphertext: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(64))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Outbox(Base):
    __tablename__ = "partners_outbox"
    __table_args__ = (Index("partners_outbox_claim", "status", "due_at"),
                     Index("partners_outbox_chat_pending", "bot_id", "chat_id", "id",
                           postgresql_where=text("status IN ('pending','processing')")),
                     Index("partners_interface_waiting_start", "interface_bot_id", "chat_id", "id",
                           postgresql_where=text("status = 'waiting_start'")),
                     UniqueConstraint("notification_state_id", "notification_generation",
                                      name="partners_outbox_notice_generation"),
                     CheckConstraint("(notification_state_id IS NULL AND notification_generation IS NULL) OR "
                                     "(notification_state_id IS NOT NULL AND notification_generation IS NOT NULL "
                                     "AND notification_generation > 0)", name="partners_outbox_notice_pair"),
                     Index("partners_outbox_sent_retention", "sent_at", "id", postgresql_where=text("status = 'sent'")),
                     Index("partners_outbox_cancelled_retention", "created_at", "id",
                           postgresql_where=text("status = 'cancelled'")))
    interface_bot_id: Mapped[int | None] = mapped_column(BigInteger)
    id: Mapped[int] = mapped_column(primary_key=True)
    bot_id: Mapped[int | None] = mapped_column(ForeignKey("partners_managed_bot.id", ondelete="RESTRICT"))
    chat_id: Mapped[int] = mapped_column(BigInteger)
    circles_notice: Mapped[bool] = mapped_column(server_default=text("false"))
    notification_state_id: Mapped[int | None] = mapped_column(
        ForeignKey("partners_buyer_notification_state.id", ondelete="RESTRICT",
                   name="partners_outbox_notice_state_fk"))
    notification_generation: Mapped[int | None] = mapped_column(Integer)
    method: Mapped[str] = mapped_column(String(64), default="sendMessage")
    payload_ciphertext: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(64))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# Register domain tables for Alembic and isolated metadata-based tests.
from . import (  # noqa: E402,F401
    buyer_models,
    buyer_notifications,
    circles_analytics_models,
    circles_campaign_models,
    circles_models,
    circles_promotion_models,
    circles_referral_models,
    content_models,
    maintenance,
    payment_models,
    team_models,
)
