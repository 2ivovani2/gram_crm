"""Storefront records. The legacy partner ledger remains independent."""
from datetime import date, datetime
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, utcnow


class Customer(Base):
    __tablename__ = "circles_customer"
    __table_args__ = (
        UniqueConstraint("telegram_id", "is_test"),
        CheckConstraint("views >= 0 AND reveals >= 0", name="circles_customer_credit_check"),
        Index("circles_customer_idle", "idle_due", postgresql_where=text("idle_due IS NOT NULL")),
        Index("circles_customer_daily", "daily_due", postgresql_where=text("daily_due IS NOT NULL")),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger)
    is_test: Mapped[bool]
    username: Mapped[str] = mapped_column(String(64), default="")
    name: Mapped[str] = mapped_column(String(160), default="")
    views: Mapped[int] = mapped_column(BigInteger, default=0)
    reveals: Mapped[int] = mapped_column(BigInteger, default=0)
    gender: Mapped[str] = mapped_column(String(8), default="all")
    inviter_id: Mapped[int | None] = mapped_column(ForeignKey("circles_customer.id"), index=True)
    qualified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    visit_day: Mapped[date | None] = mapped_column(Date)
    streak: Mapped[int] = mapped_column(default=0)
    opted_in: Mapped[bool] = mapped_column(default=False)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    idle_due: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    daily_due: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notice_revision: Mapped[int] = mapped_column(default=0)


class Author(Base):
    __tablename__ = "circles_author"
    __table_args__ = (CheckConstraint("gender IN ('female','male')", name="circles_author_gender_check"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    gender: Mapped[str] = mapped_column(String(8))
    teaser: Mapped[str] = mapped_column(String(256))
    profile: Mapped[str] = mapped_column(Text)
    published: Mapped[bool] = mapped_column(default=False)


class Clip(Base):
    __tablename__ = "circles_clip"
    __table_args__ = (Index("circles_clip_feed", "published_at", "sort_order", "id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("circles_author.id"), index=True)
    media_id: Mapped[str] = mapped_column(ForeignKey("partners_media.id"), unique=True)
    title: Mapped[str] = mapped_column(String(128))
    sort_order: Mapped[int] = mapped_column(default=0)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ClipAccess(Base):
    __tablename__ = "circles_clip_access"
    __table_args__ = (CheckConstraint("reaction IN (-1,0,1)", name="circles_clip_access_reaction_check"), Index("circles_clip_access_reaction", "clip_id", "reaction"))
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"), primary_key=True)
    clip_id: Mapped[int] = mapped_column(ForeignKey("circles_clip.id"), primary_key=True)
    accessed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reaction: Mapped[int] = mapped_column(default=0)


class AuthorAccess(Base):
    __tablename__ = "circles_author_access"
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"), primary_key=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("circles_author.id"), primary_key=True)


class Pack(Base):
    __tablename__ = "circles_pack"
    __table_args__ = (
        UniqueConstraint("kind", "units"),
        CheckConstraint("kind IN ('views','reveals') AND units > 0 AND "
                        "(kind = 'reveals' OR units IN (10,50,200,500,1000)) AND "
                        "(price_cents IS NULL OR price_cents > 0) AND (NOT published OR price_cents IS NOT NULL)", name="circles_pack_catalog_check"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(8))
    units: Mapped[int]
    price_cents: Mapped[int | None] = mapped_column(BigInteger)
    published: Mapped[bool] = mapped_column(default=False)


class Order(Base):
    __tablename__ = "circles_order"
    __table_args__ = (
        UniqueConstraint("is_test", "provider_invoice_id"),
        CheckConstraint("kind IN ('views','reveals') AND units > 0 AND price_cents > 0", name="circles_order_snapshot_check"),
        Index("circles_order_claim", "status", "due_at"),
        Index("circles_order_customer", "customer_id", "created_at"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"))
    pack_id: Mapped[int] = mapped_column(ForeignKey("circles_pack.id"))
    kind: Mapped[str] = mapped_column(String(8))
    units: Mapped[int]
    price_cents: Mapped[int] = mapped_column(BigInteger)
    is_test: Mapped[bool]
    status: Mapped[str] = mapped_column(String(24), default="queued")
    provider_invoice_id: Mapped[str | None] = mapped_column(String(128))
    invoice_url: Mapped[str | None] = mapped_column(Text)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(64))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(default=0)
    reconcile_offset: Mapped[int] = mapped_column(default=0)


class Task(Base):
    __tablename__ = "circles_task"
    __table_args__ = (CheckConstraint(
        "kind IN ('clips','streak','invite') AND target > 0 AND reward_kind IN ('views','reveals') "
        "AND (reward IS NULL OR reward > 0) AND (NOT published OR reward IS NOT NULL)", name="circles_task_reward_check"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(8))
    target: Mapped[int]
    reward_kind: Mapped[str] = mapped_column(String(8))
    reward: Mapped[int | None]
    published: Mapped[bool] = mapped_column(default=False)


class TaskClaim(Base):
    __tablename__ = "circles_task_claim"
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"), primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("circles_task.id"), primary_key=True)
    reward_kind: Mapped[str] = mapped_column(String(8))
    reward: Mapped[int]
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
