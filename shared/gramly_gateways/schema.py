"""Version-one checkout schema, installed independently in each product database."""
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB


def utcnow() -> datetime:
    return datetime.now(UTC)


def tables(metadata: Any) -> tuple[Table, Table, Table]:
    checkout = Table("gramly_gateway_checkout", metadata,
        Column("id", String(32), primary_key=True, default=lambda: uuid4().hex),
        Column("idempotency_key", String(160), nullable=False, unique=True),
        Column("target_kind", String(24), nullable=False), Column("target_id", String(64), nullable=False),
        Column("payer_id", BigInteger, nullable=False), Column("is_test", Boolean, nullable=False),
        Column("method", String(16), nullable=False), Column("currency", String(3), nullable=False),
        Column("amount", BigInteger, nullable=False),
        Column("snapshot", JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict),
        Column("provider", String(16)), Column("external_id", String(128)), Column("invoice_url", Text),
        Column("status", String(24), nullable=False, default="queued"),
        Column("error", String(64)), Column("attempts", Integer, nullable=False, default=0),
        Column("charged_amount", BigInteger), Column("merchant_amount", BigInteger),
        Column("merchant_currency", String(3)),
        Column("created_at", DateTime(timezone=True), nullable=False, default=utcnow),
        Column("paid_at", DateTime(timezone=True)), Column("invoice_created_at", DateTime(timezone=True)), Column("applied_at", DateTime(timezone=True)),
        Column("expires_at", DateTime(timezone=True), nullable=False),
        Column("due_at", DateTime(timezone=True), nullable=False, default=utcnow),
        Column("lease", String(32)), Column("lease_until", DateTime(timezone=True)),
        CheckConstraint("amount > 0 AND currency IN ('RUB','USD')", name="ck_gateway_quote"),
        CheckConstraint("method IN ('sbp','card','stripe','cashcrypto')", name="ck_gateway_method"),
        CheckConstraint("provider IS NULL OR provider IN ('cispay','bigpay')", name="ck_gateway_provider"),
        UniqueConstraint("is_test", "provider", "external_id", name="uq_gateway_external"),
        Index("ix_gateway_due", "is_test", "due_at", "id", postgresql_where=text(
            "status IN ('queued','fallback','creating','binding','pending','paid') "
            "AND (status <> 'paid' OR applied_at IS NULL)")),
        Index("ix_gateway_target", "target_kind", "target_id"),
        Index("ix_gateway_payer", "payer_id", "status"),
    )
    signal = Table("gramly_gateway_signal", metadata,
        Column("id", String(64), primary_key=True), Column("order_id", String(40), nullable=False),
        Column("is_test", Boolean, nullable=False), Column("status", String(16), nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False, default=utcnow),
        Column("due_at", DateTime(timezone=True), nullable=False, default=utcnow),
        Column("delivered_at", DateTime(timezone=True)),
        Index("ix_gateway_signal_due", "delivered_at", "due_at"))
    event = Table("gramly_gateway_event", metadata,
        Column("checkout_id", String(32), ForeignKey("gramly_gateway_checkout.id", ondelete="RESTRICT"), primary_key=True),
        Column("status", String(24), primary_key=True),
        Column("observed_at", DateTime(timezone=True), nullable=False),
        Column("source_paid_at", DateTime(timezone=True)),
        Column("currency", String(3), nullable=False), Column("amount", BigInteger, nullable=False),
        Column("charged_amount", BigInteger), Column("merchant_amount", BigInteger), Column("merchant_currency", String(3)))
    return checkout, signal, event


def models(base: Any) -> tuple[type[Any], type[Any]]:
    checkout, signal, _ = tables(base.metadata)

    class GatewayCheckout:
        pass

    class GatewaySignal:
        pass

    base.registry.map_imperatively(GatewayCheckout, checkout)
    base.registry.map_imperatively(GatewaySignal, signal)

    return GatewayCheckout, GatewaySignal
