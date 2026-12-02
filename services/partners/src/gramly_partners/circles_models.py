"""Storefront records. The legacy partner ledger remains independent."""
from datetime import date, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, utcnow


class Customer(Base):
    __tablename__ = "circles_customer"
    __table_args__ = (
        UniqueConstraint("telegram_id", "is_test"),
        CheckConstraint("trial_remaining BETWEEN 0 AND 3", name="circles_customer_trial_remaining_check"),
        CheckConstraint("views >= 0 AND reveals >= 0", name="circles_customer_credit_check"),
        Index("circles_customer_idle", "idle_due", postgresql_where=text("idle_due IS NOT NULL")),
        Index("circles_customer_daily", "daily_due", postgresql_where=text("daily_due IS NOT NULL")),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger)
    interface_bot_id: Mapped[int | None] = mapped_column(BigInteger)
    is_test: Mapped[bool]
    username: Mapped[str] = mapped_column(String(64), default="")
    name: Mapped[str] = mapped_column(String(160), default="")
    trial_remaining: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    delivery_blocked: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    views: Mapped[int] = mapped_column(BigInteger, default=0)
    reveals: Mapped[int] = mapped_column(BigInteger, default=0)
    gender: Mapped[str] = mapped_column(String(8), default="all")
    inviter_id: Mapped[int | None] = mapped_column(ForeignKey("circles_customer.id"), index=True)
    qualified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    visit_day: Mapped[date | None] = mapped_column(Date)
    streak: Mapped[int] = mapped_column(default=0)
    opted_in: Mapped[bool] = mapped_column(default=True)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    idle_due: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    daily_due: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    marketing_reserved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    screen: Mapped[dict] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    notice_revision: Mapped[int] = mapped_column(default=0)


class Category(Base):
    __tablename__ = "circles_category"
    __table_args__ = (Index("circles_category_name_unique", text("lower(name)"), unique=True),)

    id: Mapped[str] = mapped_column(String(8), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    sort_order: Mapped[int] = mapped_column(default=100, server_default=text("100"))


class Author(Base):
    __tablename__ = "circles_author"
    rich_text: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    __table_args__ = (
        CheckConstraint("price_cents > 0", name="circles_author_price_cents_check"),
        CheckConstraint("stars_price > 0", name="circles_author_stars_price_check"),
        CheckConstraint("rub_price_cents > 0", name="circles_author_rub_price_cents_check"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_username: Mapped[str | None] = mapped_column(String(32))
    photo_id: Mapped[str | None] = mapped_column(ForeignKey("partners_media.id"))
    price_cents: Mapped[int | None] = mapped_column(BigInteger)
    stars_price: Mapped[int | None] = mapped_column(Integer)
    rub_price_cents: Mapped[int | None] = mapped_column(BigInteger)
    resale_allowed: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    name: Mapped[str] = mapped_column(String(128))
    gender: Mapped[str] = mapped_column(ForeignKey("circles_category.id"))
    teaser: Mapped[str] = mapped_column(String(256))
    profile: Mapped[str] = mapped_column(Text)
    published: Mapped[bool] = mapped_column(default=False)


class Clip(Base):
    __tablename__ = "circles_clip"
    rich_text: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    __table_args__ = (
        Index("circles_clip_feed", "published_at", "sort_order", "id"),
        CheckConstraint("price_cents > 0", name="circles_clip_price_cents_check"),
        CheckConstraint("stars_price > 0", name="circles_clip_stars_price_check"),
        CheckConstraint("rub_price_cents > 0", name="circles_clip_rub_price_cents_check"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("circles_author.id"), index=True)
    media_id: Mapped[str] = mapped_column(ForeignKey("partners_media.id"), unique=True)
    title: Mapped[str] = mapped_column(String(128))
    price_cents: Mapped[int | None] = mapped_column(BigInteger)
    stars_price: Mapped[int | None] = mapped_column(Integer)
    rub_price_cents: Mapped[int | None] = mapped_column(BigInteger)
    sort_order: Mapped[int] = mapped_column(default=0)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ClipAccess(Base):
    __tablename__ = "circles_clip_access"
    __table_args__ = (CheckConstraint("reaction IN (-1,0,1)", name="circles_clip_access_reaction_check"),
                      CheckConstraint("access_kind IN ('permanent','trial')", name="circles_access_kind"),
                      Index("circles_trial_pending", "customer_id", "trial_outbox_id", postgresql_where=text("access_kind = 'trial' AND trial_delivered_at IS NULL AND NOT trial_restored")), Index("circles_clip_access_reaction", "clip_id", "reaction"))
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"), primary_key=True)
    clip_id: Mapped[int] = mapped_column(ForeignKey("circles_clip.id"), primary_key=True)
    accessed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reaction: Mapped[int] = mapped_column(default=0)
    access_kind: Mapped[str] = mapped_column(String(16), default="permanent", server_default="permanent")
    trial_outbox_id: Mapped[int | None]
    trial_offer_outbox_id: Mapped[int | None]
    trial_message_id: Mapped[int | None] = mapped_column(BigInteger)
    trial_delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    trial_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    trial_restored: Mapped[bool] = mapped_column(default=False, server_default=text("false"))


class TrialRank(Base):
    __tablename__ = "circles_trial_rank"
    __table_args__ = (
        Index("circles_trial_rank_top", "is_test", text("likes DESC"), "sort_order", "clip_id"),
        Index("circles_trial_rank_author", "is_test", "author_id", text("likes DESC"), "sort_order", "clip_id"),
        Index("circles_trial_rank_category", "is_test", "category", text("likes DESC"), "sort_order", "clip_id"),
        *(Index("circles_trial_quality_" + suffix, "is_test", *keys, text("quality DESC NULLS LAST"),
                text("reactions DESC"), "clip_id")
          for suffix, keys in [("top", []), ("author", ["author_id"]), ("category", ["category"])]),
    )
    is_test: Mapped[bool] = mapped_column(primary_key=True)
    clip_id: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[int]
    category: Mapped[str] = mapped_column(String(8))
    sort_order: Mapped[int]
    likes: Mapped[int]
    quality: Mapped[Decimal | None] = mapped_column(Numeric(24, 18))
    reactions: Mapped[int] = mapped_column(default=0, server_default="0")


class AuthorAccess(Base):
    __tablename__ = "circles_author_access"
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"), primary_key=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("circles_author.id"), primary_key=True)


class Pack(Base):
    __tablename__ = "circles_pack"
    __table_args__ = (
        UniqueConstraint("kind", "units"),
        CheckConstraint("kind IN ('views','reveals') AND units > 0 AND "
                        "(price_cents IS NULL OR price_cents > 0) AND "
                        "(NOT published OR price_cents IS NOT NULL OR stars_price IS NOT NULL OR rub_price_cents IS NOT NULL)",
                        name="circles_pack_catalog_check"),
        CheckConstraint("stars_price > 0", name="circles_pack_stars_price_check"),
        CheckConstraint("rub_price_cents > 0", name="circles_pack_rub_price_cents_check"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(8))
    units: Mapped[int]
    price_cents: Mapped[int | None] = mapped_column(BigInteger)
    stars_price: Mapped[int | None] = mapped_column(Integer)
    rub_price_cents: Mapped[int | None] = mapped_column(BigInteger)
    published: Mapped[bool] = mapped_column(default=False)


class Order(Base):
    __tablename__ = "circles_order"
    __table_args__ = (
        UniqueConstraint("is_test", "provider", "provider_invoice_id", name="uq_circles_order_provider_invoice"),
        CheckConstraint("units > 0 AND ((provider = 'crypto_pay' AND price_cents IS NOT NULL AND price_cents > 0 "
            "AND stars_amount IS NULL) OR (provider = 'telegram_stars' AND price_cents IS NULL "
            "AND stars_amount IS NOT NULL AND stars_amount > 0) OR (provider = 'hosted' "
            "AND price_cents IS NULL AND stars_amount IS NULL AND gateway_amount IS NOT NULL "
            "AND gateway_currency IS NOT NULL AND gateway_method IS NOT NULL AND gateway_amount > 0 "
            "AND gateway_currency IN ('RUB','USD') AND gateway_method IN ('sbp','card','stripe','cashcrypto'))) AND ("
            "(kind IN ('views','reveals') AND pack_id IS NOT NULL AND target_id IS NULL AND purchase IS NULL) OR "
            "(kind IN ('clip','author') AND pack_id IS NULL AND target_id IS NOT NULL AND purchase IS NOT NULL))",
            name="circles_order_snapshot_check"),
        Index("circles_order_direct_lookup", "customer_id", "kind", "target_id", "status",
              postgresql_where=text("target_id IS NOT NULL")),
        Index("circles_order_claim", "status", "due_at"),
        Index("circles_order_customer", "customer_id", "created_at"),
        Index("circles_order_reporting_created", "is_test", "created_at", "id"),
        Index("circles_order_reporting_paid", "is_test", "paid_at", "id"),
    )
    interface_bot_id: Mapped[int | None] = mapped_column(BigInteger)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"))
    pack_id: Mapped[int | None] = mapped_column(ForeignKey("circles_pack.id"))
    target_id: Mapped[int | None]
    purchase: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    kind: Mapped[str] = mapped_column(String(8))
    units: Mapped[int]
    price_cents: Mapped[int | None] = mapped_column(BigInteger)
    provider: Mapped[str] = mapped_column(String(24), default="crypto_pay", server_default="crypto_pay")
    stars_amount: Mapped[int | None] = mapped_column(Integer)
    gateway_amount: Mapped[int | None] = mapped_column(BigInteger)
    gateway_currency: Mapped[str | None] = mapped_column(String(3))
    gateway_method: Mapped[str | None] = mapped_column(String(16))
    checkout_query_id: Mapped[str | None] = mapped_column(String(128))
    is_test: Mapped[bool]
    status: Mapped[str] = mapped_column(String(24), default="queued")
    provider_invoice_id: Mapped[str | None] = mapped_column(String(128))
    invoice_url: Mapped[str | None] = mapped_column(Text)
    invoice_message_ids: Mapped[list | None] = mapped_column(JSONB)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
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
    rich_text: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    __table_args__ = (CheckConstraint(
        "kind IN ('clips','streak','invite','channel') AND target > 0 AND reward_kind IN ('views','reveals') "
        "AND (reward IS NULL OR reward > 0) AND (NOT published OR reward IS NOT NULL) "
        "AND (kind <> 'channel' OR (channel_id IS NOT NULL AND reward_kind = 'views' AND target = 1))",
        name="circles_task_reward_check"),
        Index("circles_task_channels", "is_test", "channel_id", "published"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(8))
    target: Mapped[int]
    reward_kind: Mapped[str] = mapped_column(String(8))
    reward: Mapped[int | None]
    published: Mapped[bool] = mapped_column(default=False)
    is_test: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    channel_id: Mapped[int | None] = mapped_column(BigInteger)
    channel_url: Mapped[str | None] = mapped_column(String(512))
    channel_bot_id: Mapped[int | None] = mapped_column(BigInteger)
    channel_check_status: Mapped[str] = mapped_column(String(24), default="unknown", server_default=text("'unknown'"))
    channel_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(default=1, server_default=text("1"))
    first_published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TaskClaim(Base):
    __tablename__ = "circles_task_claim"
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"), primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("circles_task.id"), primary_key=True)
    reward_kind: Mapped[str] = mapped_column(String(8))
    reward: Mapped[int]
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TaskChannel(Base):
    __tablename__ = "circles_task_channel"
    interface_bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    is_test: Mapped[bool] = mapped_column(primary_key=True)
    channel_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    title: Mapped[str] = mapped_column(String(128))
    username: Mapped[str | None] = mapped_column(String(64))
    admin_ready: Mapped[bool] = mapped_column(default=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TaskChannelClaim(Base):
    __tablename__ = "circles_task_channel_claim"
    __table_args__ = (Index("circles_task_channel_claim_task", "task_id", "claimed_at"),
        Index("circles_task_channel_claim_pending", "claimed_at", "customer_id", "channel_id",
              postgresql_where=text("analytics_processed_at IS NULL")),
        CheckConstraint("reward > 0", name="circles_task_channel_claim_reward"),)
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"), primary_key=True)
    channel_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("circles_task.id"))
    reward: Mapped[int]
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    analytics_processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TaskJoinRequest(Base):
    __tablename__ = "circles_task_join_request"
    interface_bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    is_test: Mapped[bool] = mapped_column(primary_key=True)
    channel_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"), primary_key=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class NoticeConfig(Base):
    __tablename__ = "circles_notice_config"
    rich_text: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    __table_args__ = (
        CheckConstraint("id = 1", name="circles_notice_config_id_check"),
        CheckConstraint("interval_hours IN (3,4)", name="circles_notice_config_interval_hours_check"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool]
    interval_hours: Mapped[int]
    message: Mapped[str] = mapped_column(String(500))


class RandomSpin(Base):
    __tablename__ = "circles_random_spin"
    __table_args__ = (
        CheckConstraint("stage IN ('dice','text','video','done','failed','unknown')", name="circles_random_stage_check"),
        Index("circles_random_active_customer", "customer_id", unique=True,
              postgresql_where=text("stage IN ('dice','text','video')")),
        Index("circles_random_active", "created_at", postgresql_where=text("stage IN ('dice','text','video')")),
    )
    interface_bot_id: Mapped[int | None] = mapped_column(BigInteger)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"))
    clip_id: Mapped[int] = mapped_column(ForeignKey("circles_clip.id"))
    stage: Mapped[str] = mapped_column(String(16), default="dice")
    dice_outbox_id: Mapped[int | None] = mapped_column(ForeignKey("partners_outbox.id", ondelete="SET NULL"))
    text_outbox_id: Mapped[int | None] = mapped_column(ForeignKey("partners_outbox.id", ondelete="SET NULL"))
    video_outbox_id: Mapped[int | None] = mapped_column(ForeignKey("partners_outbox.id", ondelete="SET NULL"))
    reveal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CustomerBotState(Base):
    """Archived UI state; Customer holds the materialized state of its active bot."""
    __tablename__ = "circles_customer_bot_state"
    __table_args__ = (Index("circles_bot_started", "interface_bot_id", "started_at", "customer_id"),)
    customer_id: Mapped[int] = mapped_column(ForeignKey("circles_customer.id"), primary_key=True)
    interface_bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    snapshot: Mapped[dict] = mapped_column(JSONB, default=dict)
