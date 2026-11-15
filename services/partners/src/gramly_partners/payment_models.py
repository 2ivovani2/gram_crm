"""Partners-only durable checkout, provider receipts and accounting settings."""
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, utcnow


class FinanceSettings(Base):
    __tablename__ = "partners_finance_settings"
    __table_args__ = (CheckConstraint("id = 1", name="partners_finance_settings_id_check"), CheckConstraint("stars_usd_rate IS NULL OR stars_usd_rate > 0", name="partners_finance_settings_stars_usd_rate_check"))
    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    stars_usd_rate: Mapped[Decimal | None] = mapped_column(Numeric(20, 10))
    revision: Mapped[int] = mapped_column(Integer, default=1)


class PaymentOrder(Base):
    __tablename__ = "partners_payment_order"
    __table_args__ = (
        CheckConstraint("price_cents > 0 AND expected_amount > 0", name="partners_payment_order_check"),
        CheckConstraint("owner_share_bps BETWEEN 0 AND 10000", name="partners_payment_order_owner_share_bps_check"),
        CheckConstraint("provider IN ('telegram_stars','crypto_pay','rub_mock')", name="partners_payment_order_provider_check"),
        CheckConstraint("valuation_kind IN ('actual_usd','stars_estimate','test')", name="partners_payment_order_valuation_kind_check"),
        UniqueConstraint("provider", "is_test", "provider_invoice_id"),
        Index("partners_payment_order_claim", "status", "due_at"),
        Index("partners_buyer_order_lookup", "instance_id", "buyer_telegram_id", "bundle_id",
              "publication_version", "is_test", "created_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    owner_id: Mapped[int] = mapped_column(ForeignKey("partners_owner.id", ondelete="RESTRICT"))
    bot_id: Mapped[int] = mapped_column(ForeignKey("partners_managed_bot.id", ondelete="RESTRICT"), index=True)
    instance_id: Mapped[int] = mapped_column(ForeignKey("partners_program_assignment.id", ondelete="RESTRICT"))
    program_id: Mapped[int] = mapped_column(ForeignKey("partners_program.id", ondelete="RESTRICT"))
    program_name: Mapped[str] = mapped_column(String(128))
    bundle_id: Mapped[int] = mapped_column(ForeignKey("partners_catalog_item.id", ondelete="RESTRICT"))
    publication_version: Mapped[int] = mapped_column(Integer)
    bundle_title: Mapped[str] = mapped_column(String(256))
    buyer_telegram_id: Mapped[int] = mapped_column(BigInteger)
    buyer_username: Mapped[str] = mapped_column(String(64), default="")
    provider: Mapped[str] = mapped_column(String(32))
    is_test: Mapped[bool] = mapped_column(Boolean, default=True)
    price_cents: Mapped[int] = mapped_column(BigInteger)
    owner_share_bps: Mapped[int] = mapped_column(Integer)
    original_currency: Mapped[str] = mapped_column(String(8))
    expected_amount: Mapped[Decimal] = mapped_column(Numeric(28, 10))
    valuation_kind: Mapped[str] = mapped_column(String(24))
    rate_snapshot: Mapped[dict] = mapped_column(JSONB, default=dict)
    status: Mapped[str] = mapped_column(String(32), default="queued")
    provider_invoice_id: Mapped[str | None] = mapped_column(String(128))
    invoice_url: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    reconcile_offset: Mapped[int] = mapped_column(Integer, default=0)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PaymentReceipt(Base):
    __tablename__ = "partners_payment_receipt"
    __table_args__ = (UniqueConstraint("provider", "is_test", "reference", "kind"),
                     Index("partners_payment_receipt_claim", "status", "due_at"))
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[str | None] = mapped_column(ForeignKey("partners_payment_order.id", ondelete="RESTRICT"), index=True)
    provider: Mapped[str] = mapped_column(String(32))
    reference: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(24), default="payment")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    reconcile_offset: Mapped[int] = mapped_column(Integer, default=0)
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default="received")
    bot_id: Mapped[int | None] = mapped_column(ForeignKey("partners_managed_bot.id", ondelete="RESTRICT"))
    buyer_telegram_id: Mapped[int | None] = mapped_column(BigInteger)
    original_currency: Mapped[str] = mapped_column(String(8))
    original_amount: Mapped[str] = mapped_column(String(64))
    payload_ciphertext: Mapped[str] = mapped_column(Text)
    is_test: Mapped[bool] = mapped_column(Boolean)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PaymentEvent(Base):
    __tablename__ = "partners_payment_event"
    __table_args__ = (UniqueConstraint("provider", "is_test", "event_key"), Index("partners_payment_event_claim", "status", "due_at"))
    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), default="crypto_pay")
    event_key: Mapped[str] = mapped_column(String(128))
    provider_reference: Mapped[str] = mapped_column(String(128))
    payload_ciphertext: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24), default="pending")
    is_test: Mapped[bool] = mapped_column(Boolean)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(64))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PaymentDomainEvent(Base):
    __tablename__ = "partners_payment_domain_event"
    __table_args__ = (UniqueConstraint("order_id", "kind"),
                     Index("partners_payment_domain_pending", "status", "id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("partners_payment_order.id", ondelete="RESTRICT"))
    kind: Mapped[str] = mapped_column(String(32), default="purchase_confirmed")
    sale_id: Mapped[int] = mapped_column(ForeignKey("partners_sale.id", ondelete="RESTRICT"))
    status: Mapped[str] = mapped_column(String(24), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
