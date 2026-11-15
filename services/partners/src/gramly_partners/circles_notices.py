"""Customer reminders and publication digests."""
from datetime import datetime, timedelta
from html import escape

from sqlalchemy import or_, select

from .circles_bot import MOSCOW, NOTICE_HOURS, next_scheduled_notice, notice_hours, visible
from .circles_models import Author, Clip, Customer, NoticeConfig
from .circles_ui import emoji, markup
from .models import InboxEvent, Outbox, utcnow
from .payments import enqueue


async def tick(sessions, settings, keyring):
    now = utcnow()
    async with sessions() as session, session.begin():
        config = await session.get(NoticeConfig, 1) if settings.circles_direct_sales else None
        interval = config.interval_hours if config else 4
        daily_enabled = not settings.circles_direct_sales or (settings.circles_reactivation_enabled
                                                              and config is not None and config.enabled)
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
        if now - scheduled > timedelta(minutes=15):
            return True

        if kind == "idle":
            message = f"{emoji('see')} Продолжим просмотр?"
            button = ("Открыть", "reminder", "open", "success")
            sticker_id = settings.circles_sticker_file_id
        elif settings.circles_direct_sales:
            if (scheduled.astimezone(MOSCOW).hour not in notice_hours(interval)
                    or scheduled.astimezone(MOSCOW).minute != 0
                    or user.last_activity_at > scheduled - timedelta(hours=interval)):
                return True
            message = escape(config.message if config else "В «Кружочках» тебя ждут анкеты и видео 👀")
            button = ("Смотреть кружки", "next", "watch", "success")
            sticker_id = ""
        else:
            overnight = 24 - NOTICE_HOURS[-1] + NOTICE_HOURS[0]
            interval = overnight if scheduled.astimezone(MOSCOW).hour == NOTICE_HOURS[0] else 4
            fresh = await session.scalar(select(Clip.id).join(Author).where(
                *visible(), Clip.published_at > scheduled - timedelta(hours=interval),
                Clip.published_at <= scheduled).limit(1))
            message = (f"{emoji('video')} В ленте появились новые кружки." if fresh
                       else f"{emoji('watch')} Загляни в «Кружочки».")
            button = ("Открыть ленту", "reminder", "feed", "success")
            sticker_id = settings.circles_digest_sticker_file_id if fresh else ""
        payload = {"chat_id": user.telegram_id, "text": message, "reply_markup": markup([[button]]),
                   "_circles_notice": {"kind": kind, "customer_id": user.id, "revision": user.notice_revision,
                                       "scheduled": scheduled.isoformat()}}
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
    if not settings.circles_enabled or utcnow() - datetime.fromisoformat(metadata["scheduled"]) > timedelta(minutes=15):
        return False
    user = await session.get(Customer, metadata["customer_id"])
    if (not user or not user.opted_in or user.delivery_blocked or row.chat_id != user.telegram_id
            or user.is_test != (settings.payment_environment == "test")):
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
        select(InboxEvent.id).where(InboxEvent.source_key == "owner", InboxEvent.actor_telegram_id == row.chat_id,
                                   InboxEvent.status.in_(["pending", "processing"]),
                                   InboxEvent.created_at > user.last_activity_at).limit(1))
