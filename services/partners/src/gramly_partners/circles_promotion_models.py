"""Versioned offers and durable, non-monetary gifts; never fake paid orders."""
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, utcnow


class Promotion(Base):
    __tablename__ = "circles_promotion"
    __table_args__ = (UniqueConstraint("interface_bot_id", "is_test"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    interface_bot_id: Mapped[int] = mapped_column(BigInteger)
    is_test: Mapped[bool]
    enabled: Mapped[bool] = mapped_column(default=False)
    notices_enabled: Mapped[bool] = mapped_column(default=False)
    version: Mapped[int] = mapped_column(default=1)
    title: Mapped[str] = mapped_column(String(128))
    message: Mapped[str] = mapped_column(String(1000))
    rich_text: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    template_ids: Mapped[list] = mapped_column(JSONB, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PromotionGift(Base):
    __tablename__ = "circles_promotion_gift"
    __table_args__ = (
        CheckConstraint("status IN ('pending','waiting','issued','review')", name="circles_promotion_gift_status"),
        Index("circles_promotion_gift_due", "due_at", "order_id", postgresql_where=text("status IN ('pending','waiting')")),
        Index("circles_promotion_gift_customer", "customer_id", "author_id"),
        Index("circles_promotion_gift_registry", "promotion_id", text("created_at DESC"), "order_id"),
    )
    order_id: Mapped[str] = mapped_column(ForeignKey("circles_order.id"), primary_key=True)
    promotion_id: Mapped[int] = mapped_column(ForeignKey("circles_promotion.id"))
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"))
    interface_bot_id: Mapped[int] = mapped_column(BigInteger)
    is_test: Mapped[bool]
    version: Mapped[int]
    status: Mapped[str] = mapped_column(String(16), default="pending")
    author_id: Mapped[int | None] = mapped_column(ForeignKey("circles_author.id"))
    purchase: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def id(self):
        return "g" + self.order_id

    @property
    def target_id(self):
        return self.author_id


class PromotionChange(Base):
    __tablename__ = "circles_promotion_change"
    __table_args__ = (Index("circles_promotion_change_pending", "id", postgresql_where=text("processed_at IS NULL")),
        Index("circles_promotion_behavior_retention", "processed_at", "id",
              postgresql_where=text("key LIKE 'event:%' AND processed_at IS NOT NULL")))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    key: Mapped[str] = mapped_column(String(100), unique=True)
    promotion_id: Mapped[int] = mapped_column(ForeignKey("circles_promotion.id"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    data: Mapped[dict] = mapped_column(JSONB)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
