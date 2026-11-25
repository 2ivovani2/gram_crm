"""Active storefront transport, with a silent predecessor for old payment events."""
from datetime import datetime

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert

from .models import Outbox, utcnow


def owner_source(value):
    return value == "owner" or value.startswith("owner:")


def owner_sources(column):
    return or_(column == "owner", column.like("owner:%"))


def origin(settings, row):
    return row.interface_bot_id or settings.legacy_interface_bot_id


def retired(settings, row):
    return row.bot_id is None and origin(settings, row) != settings.interface_bot_id


def interface_token(settings, identifier):
    if identifier == settings.interface_bot_id:
        return settings.interface_bot_token
    if identifier == settings.retired_interface_bot_id:
        return settings.retired_interface_bot_token
    return ""


def activated(settings, user):
    return (user.interface_bot_id or settings.legacy_interface_bot_id) == settings.interface_bot_id


async def activate(session, settings, user, at):
    """Keep business identity; swap only the bot-specific chat projection."""
    from .circles_models import CustomerBotState
    current = settings.interface_bot_id
    if user.interface_bot_id == current:
        if user.screen.get("resume_notices"):
            await release_waiting(session, user, current)
        return
    previous = user.interface_bot_id or settings.legacy_interface_bot_id
    if previous != current:
        snapshot = {"screen": user.screen, "delivery_blocked": user.delivery_blocked,
                    **{field: getattr(user, field).isoformat() if getattr(user, field) else None
                       for field in ("last_activity_at", "idle_due", "daily_due")}}
        await session.execute(insert(CustomerBotState).values(customer_id=user.id, interface_bot_id=previous,
            started_at=user.last_activity_at, snapshot=snapshot).on_conflict_do_update(
                index_elements=["customer_id", "interface_bot_id"], set_={"snapshot": snapshot}))
        saved = await session.get(CustomerBotState, (user.id, current))
        state = saved.snapshot if saved else {}
        user.screen = state.get("screen", {"reply_keyboard_removed": True})
        user.delivery_blocked = state.get("delivery_blocked", False)
        user.last_activity_at = datetime.fromisoformat(state["last_activity_at"]) if state.get("last_activity_at") else at
        user.idle_due = user.daily_due = None
        user.notice_revision += 1
    user.interface_bot_id = current
    await session.execute(insert(CustomerBotState).values(customer_id=user.id, interface_bot_id=current,
        started_at=at, snapshot={}).on_conflict_do_nothing())
    await release_waiting(session, user, current)


async def release_waiting(session, user, current):
    # Only definite, never-attempted notices wait here. Unknown sends are never replayed.
    waiting = select(Outbox.id).where(Outbox.chat_id == user.telegram_id, Outbox.bot_id.is_(None),
        Outbox.interface_bot_id == current, Outbox.status == "waiting_start").order_by(Outbox.id).limit(100)
    released = (await session.execute(update(Outbox).where(Outbox.id.in_(waiting))
        .values(status="pending", due_at=utcnow()).returning(Outbox.id))).all()
    user.screen = {**user.screen, "resume_notices": len(released) == 100}


def payment_notice(session, settings, keyring, user, payload):
    """Business receipt may cross bots; Telegram message IDs must never cross."""
    import json
    row = Outbox(chat_id=user.telegram_id, method="sendMessage", payload_ciphertext=keyring.encrypt(json.dumps(payload)))
    if settings is not None and settings.circles_enabled:
        row.interface_bot_id = settings.interface_bot_id
        if not activated(settings, user):
            row.status = "waiting_start"
    session.add(row)
    return row


def active_orders(session):
    from .circles_models import Order
    settings = session.info.get("transport_settings")
    if settings is None:
        return True
    return or_(Order.interface_bot_id == settings.interface_bot_id,
               Order.interface_bot_id.is_(None) if settings.interface_bot_id == settings.legacy_interface_bot_id else False)
