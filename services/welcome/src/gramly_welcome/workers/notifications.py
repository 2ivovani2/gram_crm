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
from ..learning import WALLET_NOTICE_EVENTS, claim_notification, finish_notification
from ..metrics import OWNER_NOTIFICATIONS, WORKER_ACTIVE
from ..models import OwnerNotification
from ..owner_bot import interface_bot
from ..owner_reply import register_notification_screen

logger = logging.getLogger(__name__)
WORKER_ID = f"{os.getenv('HOSTNAME', 'local')}:{uuid.uuid4().hex[:8]}"
_cleanup_cursor = 0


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


def announcement_pages(payload: dict[str, Any]) -> list[dict[str, Any]]:
    body = str(payload.get("body") or "")
    title = str(payload.get("title") or "Gramly Hello")
    if _utf16_length(body) + _utf16_length(title) + 16 <= 4096:
        return [payload]
    raw = body.encode("utf-16-le")
    size = len(raw) // 2
    entities = []
    for value in payload.get("entities") or []:
        try:
            entity = MessageEntity.model_validate(value)
        except (ValueError, TypeError):
            continue
        if 0 <= entity.offset < entity.offset + entity.length <= size:
            boundaries = (entity.offset, entity.offset + entity.length)
            if not any(0xDC00 <= int.from_bytes(raw[pos*2:(pos+1)*2], "little") <= 0xDFFF for pos in boundaries):
                entities.append(entity)
    spans: list[tuple[int, int]] = []
    start = 0
    atomic = {"custom_emoji", "url", "mention", "email", "phone_number", "hashtag", "cashtag", "bot_command"}
    while start < size:
        end = min(size, start + 3400)
        if 0xD800 <= int.from_bytes(raw[(end-1)*2:end*2], "little") <= 0xDBFF:
            end -= 1
        part = raw[start*2:end*2].decode("utf-16-le")
        separator = max(part.rfind("\n", max(0, len(part)-200)), part.rfind(" ", max(0, len(part)-200)))
        if separator >= 0 and end < size:
            end = start + _utf16_length(part[:separator+1])
        for entity in entities:
            if entity.type in atomic and start < entity.offset < end < entity.offset + entity.length:
                end = entity.offset
        spans.append((start, end))
        start = end
    pages = []
    for index, (start, end) in enumerate(spans):
        clipped = []
        for entity in entities:
            a, b = max(start, entity.offset), min(end, entity.offset + entity.length)
            if a >= b:
                continue
            updates: dict[str, Any] = {"offset": a-start, "length": b-a}
            if entity.type == "url" and b-a != entity.length:
                updates.update(type="text_link", url=raw[entity.offset*2:(entity.offset+entity.length)*2].decode("utf-16-le"))
            clipped.append(entity.model_copy(update=updates).model_dump(mode="json", exclude_none=True))
        page = {**payload, "title": f"{title} · {index+1}/{len(spans)}",
                "body": raw[start*2:end*2].decode("utf-16-le"), "entities": clipped}
        if index:
            page.pop("delivery", None)
        if index < len(spans)-1:
            page.pop("button_text", None)
            page.pop("button_url", None)
        pages.append(page)
    return pages


async def _announcement_payload(notification: OwnerNotification) -> dict[str, Any] | None:
    payload = dict(notification.payload)
    delivery = payload.get("delivery") or {}
    if delivery.get("phase") == "sending" and not delivery.get("message_id"):
        return payload
    pages = announcement_pages(payload) if notification.kind == "announcement" else [payload]
    if len(pages) == 1:
        return payload
    async with session_factory() as session:
        row = await session.get(OwnerNotification, notification.id, with_for_update=True, populate_existing=True)
        if row is None or row.status != "processing" or row.lease_owner != WORKER_ID or row.attempts != notification.attempts:
            return None
        # Commit all parts before the first send; reclaim sees the shortened parent and cannot enqueue them twice.
        if row.payload.get("pagination"):
            return dict(row.payload)
        for index, page in enumerate(pages):
            page["pagination"] = {"parent_id": row.id, "part": index+1, "parts": len(pages)}
            if index:
                session.add(OwnerNotification(owner_id=row.owner_id, announcement_id=row.announcement_id,
                    kind=row.kind, dedupe_key=f"announcement-page:{row.id}:{index+1}",
                    sequence=row.sequence+index, due_at=row.due_at, payload=page))
        row.payload = pages[0]
        await session.commit()
    return pages[0]


async def _prepare(notification: OwnerNotification, worker_id: str) -> tuple[int | None, bool, int | None]:
    async with session_factory() as session:
        row = await session.get(OwnerNotification, notification.id, with_for_update=True, populate_existing=True)
        if row is None or row.status != "processing" or row.lease_owner != worker_id or row.attempts != notification.attempts:
            return None, False, None
        delivery = dict(row.payload.get("delivery") or {})
        anchor = delivery.get("message_id")
        retired = delivery.get("retire_message_id")
        if delivery.get("phase") == "sending" and not anchor:
            return None, False, None  # Outcome unknown: do not blindly replay an initial send.
        group = (row.payload.get("ui") or {}).get("receipt_key")
        if not anchor and group:
            previous = await session.scalar(select(OwnerNotification).where(
                OwnerNotification.owner_id == row.owner_id,
                OwnerNotification.id < row.id,
                OwnerNotification.dedupe_key.in_([f"{group}:{event}" for event in WALLET_NOTICE_EVENTS]),
                OwnerNotification.payload["delivery"]["message_id"].astext.is_not(None),
            ).order_by(OwnerNotification.id.desc()).limit(1))
            if previous is not None:
                previous_id = (previous.payload.get("delivery") or {}).get("message_id")
                if (previous.payload.get("ui") or {}).get("temporary") and not (row.payload.get("ui") or {}).get("temporary"):
                    # Navigation may already be deleting a temporary message; never promote its ID into a receipt.
                    retired = previous_id
                else:
                    anchor = previous_id
        row.payload = {**row.payload, "delivery": {"phase": "sending", "message_id": anchor, "retire_message_id": retired}}
        await session.commit()
        return anchor if isinstance(anchor, int) else None, True, retired if isinstance(retired, int) else None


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
    if not await register_notification_screen(interface_bot(), int(telegram_id), message_id, {**(payload.get("ui") or {}), "retire_message_id": payload["delivery"].get("retire_message_id")}):
        return False
    async with session_factory() as session:
        row = await session.get(OwnerNotification, notification_id, with_for_update=True)
        if row is not None and row.status == "sent" and (row.payload.get("delivery") or {}).get("message_id") == message_id:
            row.payload = {**row.payload, "delivery": {**row.payload["delivery"], "cleanup_pending": False}}
            await session.commit()
    return True


async def _next_cleanup_id() -> int | None:
    global _cleanup_cursor
    # Seek through bounded metadata pages; never scan all sent history on an idle tick.
    async with session_factory() as session:
        rows = (await session.execute(select(OwnerNotification.id,
            OwnerNotification.payload["delivery"]["cleanup_pending"].as_boolean()).where(
                OwnerNotification.id > _cleanup_cursor,
            ).order_by(OwnerNotification.id).limit(100))).all()
    pending = next((identity for identity, flag in rows if flag is True), None)
    _cleanup_cursor = pending if pending is not None else rows[-1][0] if len(rows) == 100 else 0
    return pending


async def process_one() -> bool:
    settings = get_settings()
    async with session_factory() as session:
        claimed = await claim_notification(session, WORKER_ID, lease_seconds=settings.lease_seconds)
    if claimed is None:
        pending = await _next_cleanup_id()
        if pending is not None:
            await _cleanup(pending)
        return False
    notification, telegram_id = claimed
    payload = await _announcement_payload(notification)
    if payload is None:
        return True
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
    anchor, ready, retired = await _prepare(notification, WORKER_ID)
    error = None
    delivery: dict[str, object] = {"phase": "retry", "message_id": anchor, "retire_message_id": retired}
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
            delivery = {"phase": "delivered", "message_id": anchor, "retire_message_id": retired,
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
