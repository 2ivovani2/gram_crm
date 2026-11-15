"""Customer reminders and publication digests."""
from datetime import timedelta

from sqlalchemy import or_, select

from .circles_bot import MOSCOW, NOTICE_HOURS, next_scheduled_notice, visible
from .circles_models import Author, Clip, Customer
from .circles_ui import emoji, markup
from .models import InboxEvent, Outbox, utcnow
from .payments import enqueue


async def tick(sessions, settings, keyring):
    now = utcnow()
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer).where(Customer.opted_in,
            Customer.is_test == (settings.payment_environment == "test"),
            or_(Customer.idle_due <= now, Customer.daily_due <= now))
            .order_by(Customer.idle_due.asc().nulls_last(), Customer.daily_due.asc().nulls_last(), Customer.id)
            .limit(1).with_for_update(skip_locked=True))
        if user is None:
            return False
        if user.idle_due and user.idle_due <= now:
            scheduled = user.idle_due
            user.idle_due = None
            kind = "idle"
        else:
            scheduled = user.daily_due
            user.daily_due = next_scheduled_notice(now)
            kind = "daily"
        if now - scheduled > timedelta(minutes=15):
            return True

        if kind == "idle":
            message = f"{emoji('see')} Продолжим просмотр?"
            button = ("Открыть", "reminder", "open", "success")
            sticker_id = settings.circles_sticker_file_id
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
    from datetime import datetime

    if not settings.circles_enabled or utcnow() - datetime.fromisoformat(metadata["scheduled"]) > timedelta(minutes=15):
        return False
    user = await session.get(Customer, metadata["customer_id"])
    if (not user or not user.opted_in or row.chat_id != user.telegram_id
            or user.is_test != (settings.payment_environment == "test")):
        return False
    return (metadata["kind"] == "daily" or user.notice_revision == metadata["revision"]) and not await session.scalar(
        select(InboxEvent.id).where(InboxEvent.source_key == "owner", InboxEvent.actor_telegram_id == row.chat_id,
                                   InboxEvent.status.in_(["pending", "processing"]),
                                   InboxEvent.created_at > user.last_activity_at).limit(1))
