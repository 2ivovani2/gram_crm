"""Deliver committed UI intent without ever re-entering business handlers.

The sending marker is committed BEFORE Telegram I/O. After a process/DB failure
an edit can be retried safely; an unacknowledged first send is uncertain, never
blindly repeated. A connection-scoped actor lock spans those short transactions.
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardMarkup
from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .bot_ui import plain_markup, plain_text
from .db import owner_engine
from .metrics import OWNER_REPLIES, OWNER_RESPONSE_LATENCY, RESPONSE_STAGE_DURATION
from .models import InboxEvent, OwnerControlState, OwnerReply
from .owner_actions import ACTOR_LOCK
from .owner_ui import cleanup_owner_inputs

logger = logging.getLogger(__name__)


async def _persist(session: AsyncSession, reply: OwnerReply, **values: Any) -> None:
    async with session.begin():
        for key, value in values.items():
            setattr(reply, key, value)


async def deliver_next_reply(bot: Bot) -> bool:
    cleanup: list[tuple[int, str, int, int]] = []
    worked = await _deliver_next_reply(bot, cleanup)
    # The response and sending marker are committed; no actor lock or connection
    # remains held during best-effort deletion of superseded messages.
    for actor, key, anchor, chat_id in cleanup:
        started = monotonic()
        try:
            await cleanup_delivered_screen(bot, actor, key, anchor, chat_id)
        except Exception:
            logger.warning("Owner screen cleanup deferred")
        finally:
            RESPONSE_STAGE_DURATION.labels("hello", "cleanup").observe(monotonic() - started)
    return worked


async def cleanup_delivered_screen(bot: Bot, actor: int, key: str, anchor: int, chat_id: int) -> None:
    async with AsyncSession(owner_engine(), expire_on_commit=False) as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        state = await session.get(OwnerControlState, actor)
        if state is None:
            return
        revision = state.revision
        raw = state.storage.get(key)
        screen = json.loads(raw or "{}")
        if screen.get("message_id") != anchor:
            return
        fields = ("input_ids", "retired_preview_ids", "retired_control_ids")
        ids = list(dict.fromkeys(item for field in fields for item in screen.get(field, [])
                                 if isinstance(item, int) and item != anchor))
    remaining = set(await cleanup_owner_inputs(bot, chat_id, ids))
    removed = set(ids) - remaining
    async with AsyncSession(owner_engine(), expire_on_commit=False) as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        await session.execute(text("SET LOCAL lock_timeout = '1s'"))
        state = await session.get(OwnerControlState, actor, with_for_update=True)
        if state is None or state.revision != revision or state.storage.get(key) != raw:
            return  # New navigation owns its state; retained intent is harmless.
        for field in fields:
            screen[field] = [item for item in screen.get(field, []) if item not in removed and item != anchor]
        state.storage = {**state.storage, key: json.dumps(screen)}


async def _deliver_next_reply(bot: Bot, cleanup: list[tuple[int, str, int, int]]) -> bool:
    now = datetime.now(UTC)
    # Hold the connection explicitly: pool check-in must not leak a session
    # advisory lock to an unrelated request between the two commits.
    async with owner_engine().connect() as connection:
        actor: int | None = None
        try:
            async with AsyncSession(bind=connection, expire_on_commit=False) as session:
                async with session.begin():
                    await session.execute(text("SET LOCAL statement_timeout = '15s'"))
                    due = or_(
                        and_(OwnerReply.status.in_(["pending", "retry"]), OwnerReply.available_at <= now),
                        and_(OwnerReply.status == "sending", OwnerReply.lease_expires_at < now),
                    )
                    first_per_actor = (
                        select(OwnerReply.update_id)
                        .where(due)
                        .distinct(OwnerReply.actor_id)
                        .order_by(OwnerReply.actor_id, OwnerReply.available_at, OwnerReply.update_id)
                    )
                    candidates = (
                        await session.scalars(
                            select(OwnerReply)
                            .where(due, OwnerReply.update_id.in_(first_per_actor))
                            .order_by(OwnerReply.available_at, OwnerReply.update_id)
                            .with_for_update(skip_locked=True)
                            .limit(16)
                        )
                    ).all()
                    reply = None
                    for candidate in candidates:
                        locked = await session.scalar(
                            text(f"SELECT pg_try_advisory_lock({ACTOR_LOCK})"), {"actor": candidate.actor_id}
                        )
                        if locked:
                            reply = candidate
                            break
                    if reply is None:
                        return False
                    actor = reply.actor_id
                    state = await session.get(OwnerControlState, actor, with_for_update=True)
                    if state is None or (
                        not reply.payload.get("notification") and state.revision != reply.revision
                    ):
                        reply.status = "superseded"
                        OWNER_REPLIES.labels("superseded").inc()
                        return True
                    if reply.status == "sending" and not reply.payload.get("anchor"):
                        reply.status, reply.error = "uncertain", "initial_send_outcome_unknown"
                        OWNER_REPLIES.labels("uncertain").inc()
                        return True
                    payload = reply.payload
                    anchor = payload.get("anchor")
                    reply.status = "sending"
                    reply.attempts += 1
                    reply.lease_expires_at = now + timedelta(seconds=90)
                # No transaction across Telegram I/O. New actions for this actor
                # wait/retry; other actors continue independently.
                raw_markup = payload["markup"]
                markup: InlineKeyboardMarkup | ReplyKeyboardMarkup = (
                    ReplyKeyboardMarkup.model_validate(raw_markup) if "keyboard" in raw_markup
                    else InlineKeyboardMarkup.model_validate(raw_markup)
                )
                status, error = "delivered", ""
                delivery_method = "edit"
                available_at = now
                try:
                    if anchor:
                        assert isinstance(markup, InlineKeyboardMarkup)
                        try:
                            await bot.edit_message_text(
                                payload["text"],
                                chat_id=payload["chat_id"],
                                message_id=anchor,
                                reply_markup=markup,
                                request_timeout=15,
                            )
                        except TelegramBadRequest as exc:
                            reason = str(exc).lower()
                            if "message is not modified" in reason:
                                pass
                            elif any(
                                x in reason
                                for x in (
                                    "message to edit not found",
                                    "message can't be edited",
                                    "there is no text in the message",
                                )
                            ):
                                anchor = None
                                await _persist(session, reply, payload={**payload, "anchor": None})
                            else:
                                await bot.edit_message_text(
                                    plain_text(payload["text"]),
                                    chat_id=payload["chat_id"],
                                    message_id=anchor,
                                    reply_markup=plain_markup(markup) if isinstance(markup, InlineKeyboardMarkup) else markup,
                                    request_timeout=15,
                                )
                    if not anchor:
                        delivery_method = "send"
                        try:
                            sent = await bot.send_message(
                                payload["chat_id"], payload["text"], reply_markup=markup, request_timeout=15
                            )
                        except TelegramBadRequest:
                            sent = await bot.send_message(
                                payload["chat_id"],
                                plain_text(payload["text"]),
                                reply_markup=plain_markup(markup) if isinstance(markup, InlineKeyboardMarkup) else markup,
                                request_timeout=15,
                            )
                        anchor = sent.message_id
                except TelegramRetryAfter as exc:
                    status, error = "retry", "telegram_429"
                    available_at = now + timedelta(seconds=max(1, exc.retry_after))
                except TelegramForbiddenError:
                    status, error = "blocked", "user_blocked_or_forbidden"
                except TelegramBadRequest:
                    status, error = "failed", "invalid_screen"
                except Exception:
                    if not anchor:
                        status, error = "uncertain", "initial_send_outcome_unknown"
                    elif reply.attempts >= 12:
                        status, error = "failed", "telegram_unavailable"
                    else:
                        status, error = "retry", "telegram_unavailable"
                        available_at = now + timedelta(
                            seconds=min(60, 2**reply.attempts) + secrets.randbelow(3)
                        )
                response_latency = None
                async with session.begin():
                    if status == "delivered" and not payload.get("notification"):
                        values = dict(state.storage)
                        key = payload["storage_key"]
                        screen = json.loads(values.get(key) or "{}")
                        screen["message_id"] = anchor
                        old_anchor = payload.get("replace_anchor")
                        if isinstance(old_anchor, int) and old_anchor != anchor:
                            screen["retired_control_ids"] = list(dict.fromkeys([
                                *screen.get("retired_control_ids", []), old_anchor,
                            ]))
                        values[key] = json.dumps(screen)
                        state.storage = values
                    if status == "delivered":
                        reply.delivered_at = datetime.now(UTC)
                        received = await session.scalar(select(InboxEvent.received_at).where(
                            InboxEvent.source_key == "interface", InboxEvent.update_id == reply.update_id,
                        ))
                        response_latency = (reply.delivered_at - (received or reply.created_at)).total_seconds()
                        reply.payload = {**reply.payload, "delivered_message_id": anchor,
                                         "delivery_method": delivery_method}
                    reply.status, reply.error = status, error
                    reply.available_at = available_at
                    reply.lease_expires_at = None
                if response_latency is not None:
                    OWNER_RESPONSE_LATENCY.observe(response_latency)
                OWNER_REPLIES.labels(status).inc()
                if status == "delivered":
                    assert reply.delivered_at is not None
                    RESPONSE_STAGE_DURATION.labels("hello", "prepared_to_telegram").observe(
                        max(0, (reply.delivered_at - reply.created_at).total_seconds())
                    )
                    if not payload.get("notification") and isinstance(anchor, int):
                        cleanup.append((actor, payload["storage_key"], anchor, payload["chat_id"]))
                return True
        finally:
            if actor is not None:
                if connection.in_transaction():
                    await connection.rollback()
                await connection.execute(text(f"SELECT pg_advisory_unlock({ACTOR_LOCK})"), {"actor": actor})
                await connection.commit()
