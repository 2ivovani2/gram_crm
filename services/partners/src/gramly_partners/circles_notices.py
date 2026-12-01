"""Customer reminders and publication digests."""
from datetime import datetime, timedelta

from sqlalchemy import or_, select

from .circles_bot import MOSCOW, next_scheduled_notice, notice_hours, visible
from .circles_models import Author, Clip, ClipAccess, Customer, NoticeConfig, Order
from .circles_text import render_text
from .circles_ui import emoji, markup
from .interface_transport import activated, owner_sources
from .models import InboxEvent, Outbox, utcnow
from .payments import enqueue


async def conversion_offer(session, user):
    if user.views > 0 or user.trial_remaining > 0:
        return (f"{emoji('watch')} <b>Продолжим просмотр?</b>\nВыбирай кружки, которые тебе нравятся.",
                ("Смотреть кружки", "notice:next", "watch", "success"))
    access = bool(await session.scalar(select(ClipAccess.clip_id).where(
        ClipAccess.customer_id == user.id, ClipAccess.access_kind == "permanent").limit(1)))
    if not access:
        access = bool(await session.scalar(select(Order.id).where(
            Order.customer_id == user.id, Order.status == "paid").limit(1)))
    if access:
        return (f"{emoji('watch')} <b>Продолжим просмотр?</b>\nТвои кружки и покупки ждут тебя.",
                ("Кружки и покупки", "notice:profile", "purchases", "success"))
    return (f"{emoji('see')} <b>Хочешь ещё?</b>\nВыбери пакет просмотров и открывай кружки, которые тебе нравятся.",
            ("Выбрать просмотры", "notice:views", "shop", "success"))


async def tick(sessions, settings, keyring):
    if settings.circles_campaigns_enabled:
        from .circles_campaigns import tick as campaign_tick
        return await campaign_tick(sessions, settings, keyring)
    now = utcnow()
    async with sessions() as session, session.begin():
        config = await session.get(NoticeConfig, 1) if settings.circles_direct_sales else None
        interval = (config.interval_hours if config else 4) if settings.circles_direct_sales else None
        daily_enabled = not settings.circles_direct_sales or (settings.circles_reactivation_enabled
                                                              and config is not None and config.enabled)
        if settings.circles_conversion_enabled:
            daily_enabled = False
        active_slot = None
        daily_cutoff = now
        if settings.circles_direct_sales and daily_enabled and interval == 3:
            local = now.astimezone(MOSCOW)
            if local.hour in notice_hours(interval) and local.minute < 15:
                active_slot = local.replace(minute=0, second=0, microsecond=0)
                if active_slot.hour != 10:
                    # A subscriber may still hold a slot scheduled before the interval was changed.
                    daily_cutoff = next_scheduled_notice(active_slot)
        user = await session.scalar(select(Customer).where(Customer.opted_in, ~Customer.delivery_blocked,
            Customer.is_test == (settings.payment_environment == "test"),
            or_(Customer.interface_bot_id == settings.interface_bot_id,
                (Customer.interface_bot_id.is_(None) if settings.interface_bot_id == settings.legacy_interface_bot_id else False)),
            or_(Customer.idle_due <= now, daily_enabled and Customer.daily_due <= daily_cutoff))
            .order_by(Customer.idle_due.asc().nulls_last(), Customer.daily_due.asc().nulls_last(), Customer.id)
            .limit(1).with_for_update(skip_locked=True))
        if user is None:
            return False
        if user.idle_due and user.idle_due <= now:
            scheduled = user.idle_due
            user.idle_due = None
            kind = "idle"
        else:
            scheduled = active_slot if active_slot and user.daily_due > now else user.daily_due
            user.daily_due = next_scheduled_notice(now, interval)
            kind = "daily"
        conversion_metadata = {}
        if settings.circles_conversion_enabled:
            scheduled = user.last_activity_at + timedelta(minutes=30)
            if scheduled > now:
                user.idle_due = scheduled
                return True
            if user.marketing_reserved_at and user.marketing_reserved_at > now - timedelta(hours=24):
                return True
        if now - scheduled > timedelta(minutes=15):
            return True

        if settings.circles_conversion_enabled:
            message, button = await conversion_offer(session, user)
            user.marketing_reserved_at = now
            conversion_metadata = {"policy": 2, "reserved_at": now.isoformat(), "target": button[1]}
            sticker_id = ""
        elif kind == "idle":
            message = f"{emoji('see')} Продолжим просмотр?"
            button = ("Открыть", "notice:reminder", "open", "success")
            sticker_id = settings.circles_sticker_file_id
        elif settings.circles_direct_sales:
            if (scheduled.astimezone(MOSCOW).hour not in notice_hours(interval)
                    or scheduled.astimezone(MOSCOW).minute != 0
                    or user.last_activity_at > scheduled - timedelta(hours=interval)):
                return True
            message = render_text(config, "message")
            button = ("Смотреть кружки", "notice:next", "watch", "success")
            sticker_id = ""
        else:
            if not await session.scalar(select(Clip.id).join(Author).where(
                *visible(), Clip.published_at > scheduled - timedelta(days=1),
                Clip.published_at <= scheduled).limit(1)):
                return True
            message = f"{emoji('video')} В ленте появились новые кружки."
            button = ("Открыть ленту", "notice:reminder", "feed", "success")
            sticker_id = settings.circles_digest_sticker_file_id
        payload = {"chat_id": user.telegram_id, "text": message, "reply_markup": markup([[button]]),
                   "_circles_notice": {"kind": kind, "customer_id": user.id, "revision": user.notice_revision,
                                       "scheduled": scheduled.isoformat(), **conversion_metadata}}
        method = "sendMessage"
        if sticker_id:
            payload["sticker"] = sticker_id
            payload["_sticker_fallback"] = payload.pop("text")
            method = "sendSticker"
        else:
            payload["parse_mode"] = "HTML"
        enqueue(session, keyring, None, user.telegram_id, method, payload)
    return True


async def eligible(session, settings, row: Outbox, metadata) -> bool:
    if settings.circles_campaigns_enabled:
        return False
    if not settings.circles_enabled or utcnow() - datetime.fromisoformat(metadata["scheduled"]) > timedelta(minutes=15):
        return False
    user = await session.get(Customer, metadata["customer_id"])
    if (not user or not activated(settings, user) or not user.opted_in or user.delivery_blocked or row.chat_id != user.telegram_id
            or user.is_test != (settings.payment_environment == "test")):
        return False
    if settings.circles_conversion_enabled:
        if metadata.get("policy") != 2 or metadata["kind"] != "idle":
            return False
        reserved = datetime.fromisoformat(metadata["reserved_at"])
        if user.marketing_reserved_at != reserved or utcnow() < user.last_activity_at + timedelta(minutes=30):
            return False
        _, button = await conversion_offer(session, user)
        if metadata.get("target") != button[1]:
            return False
    if metadata["kind"] == "daily" and settings.circles_direct_sales:
        config = await session.get(NoticeConfig, 1)
        if not settings.circles_reactivation_enabled or not config or not config.enabled:
            return False
        interval = config.interval_hours if config else 4
        scheduled = datetime.fromisoformat(metadata["scheduled"])
        if (scheduled.astimezone(MOSCOW).hour not in notice_hours(interval)
                or user.last_activity_at > scheduled - timedelta(hours=interval)):
            return False
    unchanged = user.notice_revision == metadata["revision"]
    return (unchanged or metadata["kind"] == "daily" and not settings.circles_direct_sales) and not await session.scalar(
        select(InboxEvent.id).where(owner_sources(InboxEvent.source_key), InboxEvent.actor_telegram_id == row.chat_id,
                                   InboxEvent.status.in_(["pending", "processing"]),
                                   InboxEvent.created_at > user.last_activity_at).limit(1))
