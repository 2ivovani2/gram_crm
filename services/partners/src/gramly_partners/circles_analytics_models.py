"""Isolated product analytics; authoritative financial records are never pruned here."""
from datetime import date, datetime

from sqlalchemy import BigInteger, Date, DateTime, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, utcnow


class AnalyticsEvent(Base):
    __tablename__ = "circles_analytics_event"
    __table_args__ = (Index("circles_analytics_pending", "at", "id", postgresql_where=text("processed_at IS NULL")),
                      Index("circles_analytics_retention", "at", "id", postgresql_where=text("processed_at IS NOT NULL")))
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    customer_id: Mapped[int] = mapped_column(BigInteger)
    is_test: Mapped[bool]
    kind: Mapped[str] = mapped_column(String(32))
    data: Mapped[dict] = mapped_column(JSONB, default=dict)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AnalyticsPerson(Base):
    __tablename__ = "circles_analytics_person"
    __table_args__ = (Index("circles_analytics_cohorts", "is_test", "first_seen"),)
    customer_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    is_test: Mapped[bool]
    first_seen: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    firsts: Mapped[dict] = mapped_column(JSONB, default=dict)


class AnalyticsDay(Base):
    __tablename__ = "circles_analytics_day"
    __table_args__ = (Index("circles_analytics_day_realm", "is_test", "day"),)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    customer_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    is_test: Mapped[bool]
    counts: Mapped[dict] = mapped_column(JSONB, default=dict)


class AnalyticsContentDay(Base):
    __tablename__ = "circles_analytics_content_day"
    __table_args__ = (Index("circles_analytics_content_realm", "is_test", "day"),)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    is_test: Mapped[bool] = mapped_column(primary_key=True)
    clip_id: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[int]
    category: Mapped[str] = mapped_column(String(8))
    counts: Mapped[dict] = mapped_column(JSONB, default=dict)


class AnalyticsOpenDay(Base):
    __tablename__ = "circles_analytics_open_day"
    __table_args__ = (Index("circles_analytics_open_realm", "is_test", "day"),)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    customer_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    clip_id: Mapped[int] = mapped_column(primary_key=True)
    is_test: Mapped[bool]
    author_id: Mapped[int]
    category: Mapped[str] = mapped_column(String(8))


class AnalyticsFinanceChange(Base):
    __tablename__ = "circles_analytics_finance_change"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    kind: Mapped[str] = mapped_column(String(8))
    source: Mapped[str] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AnalyticsFinance(Base):
    __tablename__ = "circles_analytics_finance"
    __table_args__ = (Index("circles_analytics_finance_realm", "is_test", "created_at"),
                      Index("circles_analytics_finance_customer", "customer_id", "paid_at"))
    id: Mapped[str] = mapped_column(Text, primary_key=True)
    customer_id: Mapped[int] = mapped_column(BigInteger)
    is_test: Mapped[bool]
    provider: Mapped[str] = mapped_column(String(24))
    kind: Mapped[str] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(24))
    payment_status: Mapped[str | None] = mapped_column(String(24))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    units: Mapped[int] = mapped_column(BigInteger)
    usd_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    stars: Mapped[int] = mapped_column(BigInteger, default=0)
    rub_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    method: Mapped[str | None] = mapped_column(String(16))
    charged_amount: Mapped[int | None] = mapped_column(BigInteger)
    merchant_amount: Mapped[int | None] = mapped_column(BigInteger)
    currency: Mapped[str | None] = mapped_column(String(3))
    merchant_currency: Mapped[str | None] = mapped_column(String(3))
    invoice_created: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AnalyticsFinanceTotal(Base):
    __tablename__ = "circles_analytics_finance_total"
    is_test: Mapped[bool] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    units: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    paid: Mapped[int] = mapped_column(BigInteger, default=0)
    usd_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    stars: Mapped[int] = mapped_column(BigInteger, default=0)
    rub_cents: Mapped[int] = mapped_column(BigInteger, default=0)
    review: Mapped[int] = mapped_column(BigInteger, default=0)


class AnalyticsSlice(Base):
    """Prepared membership and monetary aggregates; page reads never collect data."""
    __tablename__ = "circles_analytics_slice"
    interface_bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    is_test: Mapped[bool] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    payload: Mapped[dict] = mapped_column(JSONB)
    size_bytes: Mapped[int] = mapped_column(default=0, server_default="0")
    source_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AnalyticsDirty(Base):
    __tablename__ = "circles_analytics_dirty"
    is_test: Mapped[bool] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
