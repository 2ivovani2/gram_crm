"""Customer opt-in reminders and publication digests."""
from datetime import timedelta

from sqlalchemy import or_, select

from .circles_bot import next_daily, visible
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
            condition = ()
            message = f"{emoji('see')} Продолжим просмотр?"
            button = ("Открыть", "reminder", "open", "success")
        else:
            scheduled = user.daily_due
            user.daily_due = next_daily(now)
            kind = "daily"
            condition = (Clip.published_at > scheduled - timedelta(days=1), Clip.published_at <= scheduled)
            message = f"{emoji('video')} В ленте появились новые кружки."
            button = ("Открыть ленту", "reminder", "feed", "success")
        if now - scheduled > timedelta(minutes=15) or not await session.scalar(
            select(Clip.id).join(Author).where(*visible(), *condition).limit(1)
        ):
            return True
        payload = {"chat_id": user.telegram_id, "text": message, "reply_markup": markup([
            [button], [("Не напоминать", "off")],
        ]), "_circles_notice": {"kind": kind, "customer_id": user.id, "revision": user.notice_revision,
                               "scheduled": scheduled.isoformat()}}
        sticker_id = settings.circles_digest_sticker_file_id if kind == "daily" else settings.circles_sticker_file_id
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
