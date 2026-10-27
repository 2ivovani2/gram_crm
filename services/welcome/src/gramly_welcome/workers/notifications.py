from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import uuid
from typing import Any

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardMarkup, MessageEntity
from prometheus_client import start_http_server
from sqlalchemy import select

from ..bot_deletion import process_deletion
from ..bot_ui import (
    DEFAULT_PREMIUM_EMOJI,
    FALLBACK_EMOJI,
    BotUiTheme,
    infer_emoji_key,
    inline_button,
    load_bot_ui_theme,
    plain_markup,
)
from ..config import get_settings
from ..db import session_factory
from ..learning import claim_notification, finish_notification
from ..metrics import OWNER_NOTIFICATIONS, WORKER_ACTIVE
from ..models import OwnerNotification
from ..owner_bot import interface_bot
from ..owner_reply import register_notification_screen

logger = logging.getLogger(__name__)
WORKER_ID = f"{os.getenv('HOSTNAME', 'local')}:{uuid.uuid4().hex[:8]}"


def _utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def notification_text_and_entities(payload: dict[str, Any], theme: BotUiTheme | None = None) -> tuple[str, list[MessageEntity]]:
    title = str(payload.get("title") or "Gramly Hello")
    body = str(payload.get("body") or "")
    ui = payload.get("ui") or {}
    key = ui.get("emoji_key") or infer_emoji_key(title)
    theme = theme or BotUiTheme(premium_emoji=DEFAULT_PREMIUM_EMOJI, enhanced=True)
    icon = FALLBACK_EMOJI.get(key, FALLBACK_EMOJI["important"])
    lead = icon + " "
    prefix = f"{lead}{title}\n\n"
    entities = [MessageEntity(type="bold", offset=_utf16_length(lead), length=_utf16_length(title))]
    custom_id = theme.premium_emoji.get(key) or theme.premium_emoji.get("important")
    if theme.enhanced and custom_id:
        entities.append(MessageEntity(type="custom_emoji", offset=0, length=_utf16_length(icon), custom_emoji_id=custom_id))
    shift = _utf16_length(prefix)
    body_entities = []
    for raw in payload.get("entities") or []:
        try:
            entity = MessageEntity.model_validate(raw)
        except (TypeError, ValueError):
            continue
        if entity.offset < 0 or entity.offset + entity.length > _utf16_length(body):
            continue
        body_entities.append(entity.model_copy(update={"offset": entity.offset + shift}))
    if body and ui.get("quote_body") and not any(e.type in {"blockquote", "expandable_blockquote"} for e in body_entities):
        entities.append(MessageEntity(type="blockquote", offset=shift, length=_utf16_length(body)))
    if ui.get("receipt_key"):
        for match in re.finditer(r"[+-]?\d+(?:[.,]\d{1,2})? (?:USDT|USD|RUB|XTR|Stars|₽)", body):
            offset = shift + _utf16_length(body[:match.start()])
            length = _utf16_length(match.group())
            if not any(e.type == "bold" and e.offset < offset + length and offset < e.offset + e.length for e in body_entities):
                entities.append(MessageEntity(type="bold", offset=offset, length=length))
    return prefix + body, [*entities, *body_entities]


async def _prepare(notification: OwnerNotification, worker_id: str) -> tuple[int | None, bool]:
    async with session_factory() as session:
        row = await session.get(OwnerNotification, notification.id, with_for_update=True, populate_existing=True)
        if row is None or row.status != "processing" or row.lease_owner != worker_id or row.attempts != notification.attempts:
            return None, False
        delivery = dict(row.payload.get("delivery") or {})
        anchor = delivery.get("message_id")
        if delivery.get("phase") == "sending" and not anchor:
            return None, False  # Outcome unknown: do not blindly replay an initial send.
        group = (row.payload.get("ui") or {}).get("receipt_key")
        if not anchor and group:
            previous = await session.scalar(select(OwnerNotification).where(
                OwnerNotification.owner_id == row.owner_id,
                OwnerNotification.id < row.id,
                OwnerNotification.payload["ui"]["receipt_key"].astext == group,
                OwnerNotification.payload["delivery"]["message_id"].astext.is_not(None),
            ).order_by(OwnerNotification.id.desc()).limit(1))
            if previous is not None:
                anchor = (previous.payload.get("delivery") or {}).get("message_id")
        row.payload = {**row.payload, "delivery": {"phase": "sending", "message_id": anchor}}
        await session.commit()
        return anchor if isinstance(anchor, int) else None, True


async def _cleanup(notification_id: int) -> bool:
    async with session_factory() as session:
        row = await session.get(OwnerNotification, notification_id)
        if row is None or row.status != "sent" or not (row.payload.get("delivery") or {}).get("cleanup_pending"):
            return True
        owner_id, payload = row.owner_id, dict(row.payload)
    from ..models import Owner
    async with session_factory() as session:
        telegram_id = await session.scalar(select(Owner.telegram_id).where(Owner.id == owner_id))
    message_id = payload["delivery"].get("message_id")
    if telegram_id is None or not isinstance(message_id, int):
        return False
    if not await register_notification_screen(interface_bot(), int(telegram_id), message_id, payload.get("ui") or {}):
        return False
    async with session_factory() as session:
        row = await session.get(OwnerNotification, notification_id, with_for_update=True)
        if row is not None and row.status == "sent" and (row.payload.get("delivery") or {}).get("message_id") == message_id:
            row.payload = {**row.payload, "delivery": {**row.payload["delivery"], "cleanup_pending": False}}
            await session.commit()
    return True


async def process_one() -> bool:
    settings = get_settings()
    async with session_factory() as session:
        claimed = await claim_notification(session, WORKER_ID, lease_seconds=settings.lease_seconds)
    if claimed is None:
        async with session_factory() as session:
            pending = await session.scalar(select(OwnerNotification.id).where(
                OwnerNotification.status == "sent",
                OwnerNotification.payload["delivery"]["cleanup_pending"].as_boolean().is_(True),
            ).order_by(OwnerNotification.id).limit(1))
        if pending is not None:
            await _cleanup(pending)
        return False
    notification, telegram_id = claimed
    payload = dict(notification.payload)
    if notification.dedupe_key.startswith("wallet:") and notification.dedupe_key.endswith(":created"):
        # Old queued creation notices are superseded by the invoice control screen.
        async with session_factory() as session:
            await finish_notification(session, notification.id, worker_id=WORKER_ID,
                attempt=notification.attempts, delivery={"phase": "superseded"})
        return True
    async with session_factory() as session:
        theme = await load_bot_ui_theme(session)
    text, entities = notification_text_and_entities(payload, theme)
    ui = payload.get("ui") or {}
    rows = []
    if payload.get("button_text") and payload.get("button_url"):
        rows.append([inline_button(str(payload["button_text"]), url=str(payload["button_url"]), style="primary", theme=theme)])
    from ..owner_ui import _legacy_navigation
    for button in ui.get("navigation") or []:
        route = str(button.get("callback_data") or "")
        if _legacy_navigation(route):
            rows.append([inline_button(str(button.get("text") or "Открыть"), callback_data=route, theme=theme)])
    if ui.get("receipt_key"):
        rows.append([inline_button("Баланс", callback_data="menu:wallet", emoji_key="subscription", theme=theme),
                     inline_button("Подписка", callback_data="menu:subscription", theme=theme)])
    markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    anchor, ready = await _prepare(notification, WORKER_ID)
    error = None
    delivery: dict[str, object] = {"phase": "retry", "message_id": anchor}
    if not ready:
        error = "initial_send_outcome_unknown"
    else:
        try:
            # A confirmed missing edit target permits a new send; network errors do not.
            if anchor:
                try:
                    await interface_bot().edit_message_text(text, chat_id=telegram_id, message_id=anchor,
                        entities=entities, parse_mode=None, reply_markup=markup, request_timeout=15)
                except TelegramBadRequest as exc:
                    reason = str(exc).lower()
                    if "message is not modified" in reason:
                        pass
                    elif "message to edit not found" in reason or "message can't be edited" in reason:
                        anchor = None
                        async with session_factory() as session:
                            row = await session.get(OwnerNotification, notification.id, with_for_update=True)
                            if row is None or row.lease_owner != WORKER_ID or row.attempts != notification.attempts:
                                return True
                            row.payload = {**row.payload, "delivery": {"phase": "sending", "message_id": None}}
                            await session.commit()
                    else:
                        await interface_bot().edit_message_text(text, chat_id=telegram_id, message_id=anchor,
                            entities=[e for e in entities if e.type != "custom_emoji"], parse_mode=None,
                            reply_markup=plain_markup(markup), request_timeout=15)
            if not anchor:
                try:
                    sent = await interface_bot().send_message(telegram_id, text, entities=entities,
                        parse_mode=None, reply_markup=markup, request_timeout=15)
                except TelegramBadRequest:
                    sent = await interface_bot().send_message(telegram_id, text,
                        entities=[e for e in entities if e.type != "custom_emoji"], parse_mode=None,
                        reply_markup=plain_markup(markup), request_timeout=15)
                anchor = sent.message_id
            delivery = {"phase": "delivered", "message_id": anchor,
                        "cleanup_pending": bool(ui.get("receipt_key") or ui.get("temporary"))}
        except TelegramRetryAfter:
            error = "telegram_429"
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            error = type(exc).__name__
        except Exception:
            error = "telegram_unavailable" if anchor else "initial_send_outcome_unknown"
    OWNER_NOTIFICATIONS.labels(notification.kind, "retry" if error else "sent").inc()
    async with session_factory() as session:
        await finish_notification(session, notification.id, worker_id=WORKER_ID,
            attempt=notification.attempts, error=error, max_attempts=settings.max_attempts, delivery=delivery)
    if error is None and delivery.get("cleanup_pending"):
        await _cleanup(notification.id)
    return True


async def worker_loop() -> None:
    logging.basicConfig(level=logging.INFO)
    logger.info("Starting Gramly Welcome notification worker")
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for event_signal in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(event_signal, stopping.set)
    WORKER_ACTIVE.labels("notifications").inc()
    try:
        while not stopping.is_set():
            if await process_one():
                continue
            try:
                if await process_deletion():
                    await asyncio.sleep(0.25)
                    continue
            except Exception as exc:
                logger.warning("Bot deletion deferred class=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(stopping.wait(), timeout=1)
            except TimeoutError:
                pass
    finally:
        WORKER_ACTIVE.labels("notifications").dec()


def run() -> None:
    start_http_server(9090)
    asyncio.run(worker_loop())


if __name__ == "__main__":
    run()
