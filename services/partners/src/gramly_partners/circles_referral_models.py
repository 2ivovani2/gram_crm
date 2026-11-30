"""Circles-only USDT liabilities; financial history is never technical retention."""
from datetime import date, datetime
from uuid import uuid4

from sqlalchemy import BigInteger, CheckConstraint, Date, DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, utcnow


class ReferralWallet(Base):
    __tablename__ = "circles_referral_wallet"
    __table_args__ = (CheckConstraint("pending >= 0 AND reserved >= 0 AND paid >= 0", name="circles_referral_wallet_amounts"),)
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"), primary_key=True)
    pending: Mapped[int] = mapped_column(BigInteger, default=0)
    balance: Mapped[int] = mapped_column(BigInteger, default=0)
    reserved: Mapped[int] = mapped_column(BigInteger, default=0)
    paid: Mapped[int] = mapped_column(BigInteger, default=0)
    revision: Mapped[int] = mapped_column(default=1)


class ReferralSale(Base):
    __tablename__ = "circles_referral_sale"
    __table_args__ = (Index("circles_referral_sale_due", "due_at", "order_id"),
        Index("circles_referral_sale_inviter", "inviter_id", "paid_at"),
        Index("circles_referral_sale_buyer", "customer_id", "paid_at"),
        Index("circles_referral_sale_valuation", "is_test", "stage", "order_id"),
        Index("circles_referral_sale_pending_inviter", "inviter_id", "order_id", postgresql_where=text("stage = 'valuation'")),
        CheckConstraint("base_amount > 0 AND refunded_amount BETWEEN 0 AND base_amount", name="circles_referral_sale_amounts"))
    order_id: Mapped[str] = mapped_column(ForeignKey("circles_order.id"), primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"))
    inviter_id: Mapped[int | None] = mapped_column(ForeignKey("circles_customer.id"))
    is_test: Mapped[bool]
    provider: Mapped[str] = mapped_column(String(24))
    currency: Mapped[str] = mapped_column(String(3))
    base_amount: Mapped[int] = mapped_column(BigInteger)
    stars_rate: Mapped[str] = mapped_column(String(32))
    policy_version: Mapped[str] = mapped_column(String(64))
    paid_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    hold_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    stage: Mapped[str] = mapped_column(String(16), default="valuation")
    valuation: Mapped[dict | None] = mapped_column(JSONB)
    base_micro: Mapped[int | None] = mapped_column(BigInteger)
    commission_micro: Mapped[int | None] = mapped_column(BigInteger)
    refunded_amount: Mapped[int] = mapped_column(BigInteger, default=0)
    applied_refund: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReferralPayout(Base):
    __tablename__ = "circles_referral_payout"
    __table_args__ = (
        Index("circles_referral_payout_active", "customer_id", unique=True,
              postgresql_where=text("status IN ('requested','processing','review')")),
        Index("circles_referral_payout_history", "customer_id", "created_at"),
        Index("circles_referral_payout_status", "is_test", "status", "created_at"),
        Index("circles_referral_payout_tx", "is_test", "tx_hash", unique=True, postgresql_where=text("tx_hash IS NOT NULL")),
        CheckConstraint("amount_micro > 0 AND network_fee_micro >= 0", name="circles_referral_payout_amounts"),
        CheckConstraint("status IN ('requested','processing','review','paid','rejected','cancelled')", name="circles_referral_payout_states"),
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: uuid4().hex)
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"))
    is_test: Mapped[bool]
    amount_micro: Mapped[int] = mapped_column(BigInteger)
    address_ciphertext: Mapped[str] = mapped_column(Text)
    quote: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(16), default="requested")
    revision: Mapped[int] = mapped_column(default=1)
    tx_hash: Mapped[str | None] = mapped_column(String(64))
    network_fee_micro: Mapped[int] = mapped_column(BigInteger, default=0)
    reason: Mapped[str] = mapped_column(String(512), default="")
    actor: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReferralEntry(Base):
    __tablename__ = "circles_referral_entry"
    __table_args__ = (Index("circles_referral_entry_customer", "customer_id", "id"),
                      Index("circles_referral_entry_realm", "is_test", "id"))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    key: Mapped[str] = mapped_column(String(160), unique=True)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("circles_customer.id"))
    is_test: Mapped[bool]
    kind: Mapped[str] = mapped_column(String(24))
    order_id: Mapped[str | None] = mapped_column(ForeignKey("circles_order.id"))
    payout_id: Mapped[str | None] = mapped_column(ForeignKey("circles_referral_payout.id"))
    pending_delta: Mapped[int] = mapped_column(BigInteger, default=0)
    balance_delta: Mapped[int] = mapped_column(BigInteger, default=0)
    reserved_delta: Mapped[int] = mapped_column(BigInteger, default=0)
    paid_delta: Mapped[int] = mapped_column(BigInteger, default=0)
    metrics: Mapped[dict] = mapped_column(JSONB, default=dict)
    actor: Mapped[str] = mapped_column(String(128), default="")
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReferralRate(Base):
    __tablename__ = "circles_referral_rate"
    is_test: Mapped[bool] = mapped_column(primary_key=True)
    values: Mapped[dict] = mapped_column(JSONB)
    source_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReferralDay(Base):
    __tablename__ = "circles_referral_day"
    is_test: Mapped[bool] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    metrics: Mapped[dict] = mapped_column(JSONB, default=dict)


class ReferralTotal(Base):
    __tablename__ = "circles_referral_total"
    is_test: Mapped[bool] = mapped_column(primary_key=True)
    metrics: Mapped[dict] = mapped_column(JSONB, default=dict)
    source_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReferralParticipant(Base):
    __tablename__ = "circles_referral_participant"
    __table_args__ = (Index("circles_referral_participant_inviter", "inviter_id", "joined_at", "customer_id"),)
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"), primary_key=True)
    inviter_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"))
    is_test: Mapped[bool]
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
