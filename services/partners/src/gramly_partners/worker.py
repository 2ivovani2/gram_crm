from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import secrets
import signal
import tempfile
import time
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException
from prometheus_client import Counter, Gauge, start_http_server
from sqlalchemy import BigInteger, DateTime, String, and_, bindparam, case, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from .bot import (
    LEGAL_COMMANDS,
    bot_operation,
    client_event,
    connect,
    enqueue,
    owner_event,
    owner_message_command,
    registry_free,
)
from .circles_screen import finish_keyboard_remove, finish_screen, prepare_screen, screen_customer
from .config import Settings, get_settings
from .content_models import ContentCycle
from .crypto import TokenKeyring
from .db import build_session_factory
from .interface_transport import activated, interface_token, origin, owner_source, owner_sources
from .interface_transport import retired as is_retired
from .metrics import CIRCLES_RESPONSE, DELIVERY_LAG, LOOP_HEARTBEAT, OWNER_RESPONSE, observe_operation
from .models import InboxEvent, ManagedBot, Media, Outbox, Owner, OwnerState, PayoutRequest, utcnow
from .owner_ui import (
    RENDER_METHOD,
    cleanup_input,
    owner_state,
    prepare_owner_notice,
    save_ui,
    screen_payload,
    ui_data,
)
from .payment_models import PaymentEvent, PaymentOrder, PaymentReceipt
from .telegram import Telegram, TelegramError

DEPTH = Gauge("partners_queue_depth", "Ready durable work", ["queue", "status"])
AGE = Gauge("partners_oldest_pending_age_seconds", "Age of ready durable work", ["queue"])
HEARTBEAT = Gauge("partners_worker_heartbeat_timestamp_seconds", "Worker loop heartbeat")
PAUSED = Gauge("partners_hello_paused", "Optional background paused for shared critical queue pressure")
METRICS_UPDATED = Gauge("partners_queue_metrics_updated_seconds", "Last successful bounded queue sample")
TERMINAL_UPDATED = Gauge("partners_terminal_metrics_updated_seconds", "Time of cached historical diagnostics")
RETENTION_UPDATED = Gauge("partners_retention_updated_seconds", "Last completed technical retention batch", ["queue"])
RETENTION_REMOVED = Counter("partners_retention_removed_total", "Expired technical records removed", ["queue"])
CONTENT_DEFICIT = Gauge("partners_content_deficit", "Outstanding bundle slots in pending cycles")
logger = logging.getLogger(__name__)
SEND_METHODS = ("sendMessage", "sendPhoto", "sendVideoNote", "sendSticker", "sendDice")
ORDERED_METHODS = (*SEND_METHODS, RENDER_METHOD, "editMessageText", "editMessageReplyMarkup", "editMessageMedia")
SHUTDOWN_WARNING_SECONDS = 80
# Optional notices must not hold the pressure gate that pauses their own delivery.
REQUIRED_OUTBOX = and_(Outbox.notification_state_id.is_(None), ~Outbox.circles_notice)
REQUIRED_OWNER_REPLY = and_(Outbox.bot_id.is_(None), REQUIRED_OUTBOX)


def lock_key(value: str) -> int:
    return int.from_bytes(hashlib.sha256(value.encode()).digest()[:8], "big", signed=True)


@lru_cache(maxsize=32)
def claim_statements(model, background_paused=False, lane=None):
    # Cache only statement structure; clocks, bot origin and fairness cursor remain per claim.
    now = bindparam("claim_now", type_=DateTime(timezone=True))
    legacy_id = bindparam("claim_legacy_id", type_=BigInteger)
    after = bindparam("claim_after", type_=String)
    expired_sends = None
    if model is Outbox:
        expired = select(Outbox.id).where(
            Outbox.status == "processing", Outbox.lease_until < now,
            Outbox.method.in_(SEND_METHODS),
        ).order_by(Outbox.lease_until, Outbox.id).limit(100).with_for_update(skip_locked=True).cte("expired_sends")
        expired_sends = update(Outbox).where(Outbox.id.in_(select(expired.c.id))).values(
            status="unknown", last_error_code="send_outcome_unknown", lease_token=None, lease_until=None)
    expired_processing = and_(model.status == "processing", model.lease_until < now)
    if model is Outbox:
        expired_processing = and_(expired_processing, Outbox.method.not_in(SEND_METHODS))
    available = or_(and_(model.status == "pending", model.due_at <= now), expired_processing)
    query = select(model).where(available)
    if model is Outbox and lane in {"payment", "normal"}:
        query = query.where(Outbox.method == "answerPreCheckoutQuery" if lane == "payment"
                            else Outbox.method != "answerPreCheckoutQuery")
    if model is Outbox and lane == "normal":
        query = query.where(Outbox.method != "sendVideoNote", Outbox.bot_id.is_not(None))
    if model is Outbox and lane == "reply":
        query = query.where(Outbox.bot_id.is_(None), Outbox.method.not_in(("answerPreCheckoutQuery", "sendVideoNote")))
    if model is Outbox and lane == "media":
        query = query.where(Outbox.method == "sendVideoNote")
    if model is Outbox and background_paused:
        query = query.where(Outbox.notification_state_id.is_(None), ~Outbox.circles_notice)

    if model is Outbox:
        prior = aliased(Outbox)
        blocked = select(prior.id).where(
            prior.id < Outbox.id, prior.chat_id == Outbox.chat_id,
            prior.bot_id.is_not_distinct_from(Outbox.bot_id),
            func.coalesce(prior.interface_bot_id, legacy_id) == func.coalesce(Outbox.interface_bot_id, legacy_id),
            prior.method.in_(ORDERED_METHODS), prior.status.in_(["pending", "processing"]),
            or_(~prior.circles_notice, Outbox.circles_notice, prior.status == "processing"),
        ).exists()
        source = func.concat(func.coalesce(Outbox.bot_id, 0), ":", func.coalesce(Outbox.interface_bot_id, legacy_id), ":", Outbox.chat_id)
        query = query.where(or_(Outbox.method.not_in(ORDERED_METHODS), ~blocked))
        query = query.order_by((Outbox.method != "answerPreCheckoutQuery"),
                               or_(Outbox.notification_state_id.is_not(None), Outbox.circles_notice),
                               case((source > after, 0), else_=1), source,
                               (Outbox.method != "answerCallbackQuery"), (Outbox.method != "deleteMessage"), model.due_at, model.id)
    else:
        previous = aliased(InboxEvent)
        earlier = select(previous.id).where(
            previous.id < InboxEvent.id, previous.source_key == InboxEvent.source_key,
            previous.status.in_(["pending", "processing"]),
            or_(~owner_sources(InboxEvent.source_key),
                previous.actor_telegram_id.is_not_distinct_from(InboxEvent.actor_telegram_id))).exists()
        query = query.where(or_(~or_(owner_sources(InboxEvent.source_key), InboxEvent.source_key.like("operation:%")),
                                ~earlier))
        if lane:
            query = query.where(owner_sources(InboxEvent.source_key) if lane == "owner"
                                else InboxEvent.source_key.like(f"{lane}:%"))
        source = case((owner_sources(InboxEvent.source_key), func.concat(InboxEvent.source_key, ":", InboxEvent.actor_telegram_id)),
                      else_=InboxEvent.source_key)
        priority = case((owner_sources(InboxEvent.source_key), 0),
                        (InboxEvent.source_key.like("operation:%"), 1), else_=2)
        query = query.order_by(*([priority] if lane is None else []),
                               case((source > after, 0), else_=1),
                               source, model.due_at, model.id)
    return query.limit(1).with_for_update(skip_locked=True), expired_sends


async def claim(sessions: async_sessionmaker[AsyncSession], model: Any, lease_seconds: int,
                *, background_paused: bool = False, lane: str | None = None,
                cursors: dict[str, str] | None = None, stop: asyncio.Event | None = None) -> tuple[int, str] | None:
    if stop is not None and stop.is_set():
        return None
    now = utcnow()
    transport = getattr(sessions, "kw", {}).get("info", {}).get("transport_settings")
    legacy_id = transport.legacy_interface_bot_id if transport else 0
    query, expired_sends = claim_statements(model, background_paused, lane)
    params = {"claim_now": now, "claim_legacy_id": legacy_id,
              "claim_after": (cursors or {}).get("outbox" if model is Outbox else lane or "all", "")}
    async with sessions() as session, session.begin():
        if expired_sends is not None:
            # A crash after Telegram accepted a send must never replay the response blindly.
            await session.execute(expired_sends, params)
        row = await session.scalar(query, params)
        if row is None or (stop is not None and stop.is_set()):
            return None
        row.status, row.lease_token = "processing", secrets.token_hex(16)
        row.lease_until = now + timedelta(seconds=lease_seconds)
        row.attempts += 1
        if model is InboxEvent and cursors is not None:
            cursors[lane or "all"] = (f"{row.source_key}:{row.actor_telegram_id}" if owner_source(row.source_key) else row.source_key)
        elif model is Outbox and cursors is not None:
            cursors["outbox"] = f"{row.bot_id or 0}:{row.interface_bot_id or legacy_id}:{row.chat_id}"
        return row.id, row.lease_token


async def retry(sessions: async_sessionmaker[AsyncSession], model: Any, identifier: int, lease: str,
                exc: TelegramError, settings: Settings, keyring: TokenKeyring) -> None:
    async with sessions() as session, session.begin():
        session.info["owner_ui_enabled"] = settings.owner_ui_enabled
        row = await session.scalar(select(model).where(model.id == identifier, model.lease_token == lease)
                                   .with_for_update())
        if row is None:
            return
        session.info["transport_settings"] = settings
        session.info["interface_origin"] = origin(settings, row)
        row.last_error_code = exc.code
        row.lease_until, row.lease_token = None, None
        if exc.ambiguous:
            row.status = "unknown" if model is Outbox else "dead"
        elif exc.retry_after is not None and row.attempts < settings.max_attempts:
            row.status = "pending"
            row.due_at = utcnow() + timedelta(seconds=max(exc.retry_after, min(300, 2**row.attempts)) + random.random())
        else:
            row.status = "dead"
        if model is Outbox and settings.circles_enabled:
            from .circles_trial import failed
            await failed(session, row, keyring)
            if row.circles_notice and settings.circles_campaigns_enabled:
                from .circles_campaigns import result as campaign_result
                await campaign_result(session, row, status={"pending": "queued", "unknown": "unknown"}.get(row.status, "error"),
                                      error_code=exc.code)
        if model is InboxEvent and row.status == "dead":
            try:
                session.info["owner_ui_request_id"] = (json.loads(keyring.decrypt(row.payload_ciphertext)).get("request_id")
                                                       if row.source_key.startswith("operation:") else None)
            except Exception:
                session.info["owner_ui_request_id"] = None
            row.payload_ciphertext = keyring.encrypt("{}")
            row.finished_at = utcnow()
            if (owner_source(row.source_key) or row.source_key.startswith("operation:onboard:")) and settings.owner_allowed(row.actor_telegram_id):
                await prepare_owner_notice(session, settings, row.actor_telegram_id)
                enqueue(session, keyring, row.actor_telegram_id,
                        "⚠️ Не удалось завершить действие. Откройте /start и повторите попытку. Токен потребуется отправить заново.")
        if row.bot_id and (exc.code == "token_revoked" or (model is InboxEvent and row.status == "dead")):
            bot = await session.scalar(select(ManagedBot).where(ManagedBot.id == row.bot_id).with_for_update())
            if bot is not None and bot.status != "detached":
                changed = bot.status != "error" or bot.last_error_code != exc.code
                bot.status, bot.last_error_code = "error", exc.code
                if changed:
                    bot.revision += 1
                    from .content import record_state
                    await record_state(session, bot, "error")
                    from .content import notify
                    await notify(session, f"bot-error:{bot.id}:{bot.revision}", "bot_error",
                                 "Боту требуется внимание владельца", {"bot_id": bot.id, "title": bot.title,
                                                                       "error_code": exc.code})
                    owner = await session.get(Owner, bot.owner_id)
                    if owner:
                        import html
                        await prepare_owner_notice(session, settings, owner.telegram_id)
                        enqueue(session, keyring, owner.telegram_id,
                                f"⚠️ Боту <b>{html.escape(bot.title)}</b> нужно внимание. "
                                "Проверьте состояние в кабинете. При отзыве токена подключите его заново через выбор ПП.")


async def inbox_preflight(sessions, settings, telegram, keyring, identifier, lease):
    async with sessions() as session:
        row = await session.scalar(select(InboxEvent).where(InboxEvent.id == identifier,
                                                           InboxEvent.lease_token == lease))
        if row is None:
            return None, None
        source, actor, bot_id = row.source_key, row.actor_telegram_id, row.bot_id
        task_operation = settings.circles_enabled and source.startswith("operation:circles_task_check:")
        if not task_operation and settings.circles_enabled and (owner_source(source) or source.startswith("operation:")):
            return None, None
        payload = json.loads(keyring.decrypt(row.payload_ciphertext))
        if owner_source(source) and settings.legal_documents_enabled and owner_message_command(payload) in LEGAL_COMMANDS:
            return None, None
        force = False
        if owner_source(source) and actor:
            state = await owner_state(session, actor)
            raw = (payload.get("callback_query") or {}).get("data")
            force = raw == "required-channel:check" or bool(state and (
                ui_data(state).get("actions") or {}).get(raw) == "required-channel:check")
        bot = await session.get(ManagedBot, bot_id) if bot_id else None
        snapshot = ({"revision": bot.revision, "status": bot.status, "telegram_id": bot.telegram_id,
                     "token": keyring.decrypt(bot.token_ciphertext), "secret": bot.webhook_secret}
                    if bot and bot.token_ciphertext else None)
    if task_operation:
        from .circles_tasks import tasks_operation_preflight
        return None, await tasks_operation_preflight(sessions, settings, telegram, keyring, identifier, lease)
    if owner_source(source) and actor and settings.owner_allowed(actor):
        from .required_channel import check_membership
        return await check_membership(sessions, settings, telegram, actor, force=force), None
    if source.startswith("operation:onboard:") and payload.get("kind") == "connect_token":
        token = payload.get("token", "")
        try:
            me = await telegram.call(token, "getMe")
        except TelegramError as exc:
            if exc.retry_after is not None:
                raise
            return None, {"error": exc}
        if not isinstance(me, dict) or type(me.get("id")) is not int or me.get("is_bot") is not True:
            raise TelegramError("invalid_bot_identity")
        free = await registry_free(telegram.client, settings, me["id"])
        info = await telegram.call(token, "getWebhookInfo")
        return None, {"me": me, "registry_free": free, "webhook": info}
    if source.startswith("operation:") and snapshot and payload.get("revision") == snapshot["revision"]:
        expected = f"{settings.public_webhook_base_url.rstrip('/')}/webhooks/clients/{bot_id}"
        try:
            info = await telegram.call(snapshot["token"], "getWebhookInfo")
        except TelegramError as exc:
            if payload.get("kind") != "detach" or exc.code != "token_revoked":
                raise
            info = {"url": "", "cleanup_unconfirmed": True}
        if payload.get("kind") == "detach":
            if info.get("url") == expected:
                await telegram.call(snapshot["token"], "deleteWebhook", {"drop_pending_updates": False})
        elif snapshot["status"] in {"connecting", "active", "paused"}:
            if not await registry_free(telegram.client, settings, snapshot["telegram_id"]):
                raise TelegramError("hello_bot_conflict")
            if info.get("url") and info["url"] != expected:
                raise TelegramError("foreign_webhook")
            await telegram.call(snapshot["token"], "setWebhook", {"url": expected, "secret_token": snapshot["secret"],
                                "allowed_updates": ["message", "callback_query"], "max_connections": 10})
            await telegram.call(snapshot["token"], "setMyCommands", {"commands": [{"command": "start", "description": "Начать"}]})
            verified = await telegram.call(snapshot["token"], "getWebhookInfo")
            if verified.get("url") != expected:
                raise TelegramError("webhook_unconfirmed", retry_after=10)
        return None, {"webhook": info}
    return None, None


async def process_inbox(sessions: async_sessionmaker[AsyncSession], settings: Settings, telegram: Telegram,
                        keyring: TokenKeyring, identifier: int, lease: str) -> None:
    membership, probe = await inbox_preflight(sessions, settings, telegram, keyring, identifier, lease)
    async with sessions() as session, session.begin():
        session.info["owner_ui_enabled"] = settings.owner_ui_enabled
        row = await session.scalar(select(InboxEvent).where(InboxEvent.id == identifier,
                                   InboxEvent.lease_token == lease).with_for_update())
        if row is None:
            return
        session.info["transport_settings"] = settings
        session.info["interface_origin"] = origin(settings, row)
        if settings.circles_enabled and owner_source(row.source_key) and is_retired(settings, row):
            row.status, row.finished_at = "done", utcnow()
            row.lease_token = row.lease_until = None
            return
        if row.actor_telegram_id is not None and owner_source(row.source_key):
            locked = await session.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"),
                                          {"key": lock_key(f"partners:{row.source_key}:{row.actor_telegram_id}")})
            earlier = await session.scalar(select(InboxEvent.id).where(
                InboxEvent.source_key == row.source_key, InboxEvent.actor_telegram_id == row.actor_telegram_id,
                InboxEvent.id < row.id, InboxEvent.status.in_(["pending", "processing"]),
            ).limit(1))
            if not locked or earlier:
                row.status, row.lease_token, row.lease_until = "pending", None, None
                row.due_at = utcnow() + timedelta(seconds=0.5)
                row.attempts -= 1
                return
        payload = json.loads(keyring.decrypt(row.payload_ciphertext))
        session.info["owner_ui_request_id"] = payload.get("request_id") if row.source_key.startswith("operation:") else None
        started_at = row.created_at
        if row.source_key.startswith("operation:") and isinstance(payload.get("started_at"), str):
            try:
                accepted = datetime.fromisoformat(payload["started_at"])
                if accepted.tzinfo is not None and accepted <= started_at:
                    started_at = accepted
            except ValueError:
                pass
        session.info["owner_operation_started_at"] = started_at.isoformat()
        operation = ("owner" if owner_source(row.source_key) else
                     "onboard" if row.source_key.startswith("operation:onboard:") else
                     payload.get("kind") if row.source_key.startswith("operation:") and payload.get("kind") in {"configure", "detach"} else
                     "payment" if row.source_key.startswith("payment:") else "client")
        if row.source_key.startswith("payment:"):
            from .circles_payments import process_stars_update
            from .payments import process_update
            realm = row.source_key.split(":")[2]
            ingress_is_test = (realm == "test" if realm in {"test", "live"}
                               else settings.telegram_test_environment)
            if not await process_stars_update(session, settings, keyring, payload, bot_id=row.bot_id,
                                             ingress_is_test=ingress_is_test):
                await process_update(session, settings, keyring, payload, bot_id=row.bot_id,
                                     ingress_is_test=ingress_is_test)
        elif owner_source(row.source_key) and settings.circles_enabled:
            from .circles_bot import handle
            from .circles_tasks import process_channel_update
            if not await process_channel_update(session, settings, keyring, row, payload):
                await handle(session, settings, keyring, row, payload)
        elif settings.circles_enabled and row.source_key.startswith("operation:circles_task_check:"):
            from .circles_tasks import process_task_operation
            await process_task_operation(session, settings, keyring, row, payload, probe)
        elif settings.circles_enabled and row.source_key.startswith("operation:"):
            # Legacy onboarding intents remain stored for operator review.
            row.status, row.lease_token, row.lease_until = "dead", None, None
            return
        elif owner_source(row.source_key):
            session.info["owner_event_created_at"] = row.created_at.isoformat()
            await owner_event(session, settings, keyring, telegram, payload, membership)
        elif payload.get("kind") == "connect_token" and row.source_key.startswith("operation:onboard:"):
            owner = await session.get(Owner, payload.get("owner_id"))
            if owner and settings.owner_allowed(owner.telegram_id):
                await prepare_owner_notice(session, settings, owner.telegram_id)
                state = OwnerState(owner_id=owner.id, program_id=payload.get("program_id"), step="token", revision=1)
                await connect(session, settings, keyring, telegram, owner, state, payload.get("token", ""), probe)
        elif row.source_key.startswith("operation:"):
            if not settings.owner_ui_enabled:
                chat_id = await session.scalar(select(Owner.telegram_id).join(ManagedBot, ManagedBot.owner_id == Owner.id)
                                               .where(ManagedBot.id == row.bot_id))
                if chat_id:
                    await prepare_owner_notice(session, settings, chat_id)
            await bot_operation(session, settings, keyring, telegram, row, payload, probe)
        else:
            await client_event(session, settings, keyring, row, payload)
        row.status, row.finished_at = "done", utcnow()
        row.lease_token, row.lease_until = None, None
        # Keep the deduplication receipt without retaining completed token-bearing updates.
        row.payload_ciphertext = keyring.encrypt("{}")
    observe_operation(operation, max(0, (utcnow() - started_at).total_seconds()),
                      "error" if probe and probe.get("error") else "success")


def finish_outbox(row, keyring, status="sent"):
    row.status = status
    row.sent_at = utcnow() if status == "sent" else None
    row.lease_token, row.lease_until = None, None
    row.payload_ciphertext = keyring.encrypt("{}")


async def owns_outbox_lease(sessions, identifier, lease):
    async with sessions() as session:
        return await session.scalar(select(Outbox.id).where(
            Outbox.id == identifier, Outbox.lease_token == lease, Outbox.status == "processing",
            Outbox.lease_until > utcnow())) is not None


async def process_outbox(sessions: async_sessionmaker[AsyncSession], settings: Settings, telegram: Telegram,
                         keyring: TokenKeyring, identifier: int, lease: str) -> None:
    async def allowed_media(session, bot, chat_id, payload):
        if "circles_clip_id" in payload and bot is None:
            from .circles_bot import delivery_media

            return await delivery_media(session, settings, chat_id, payload, outbox_id=identifier) if settings.circles_enabled else None
        from .buyer import media_for_delivery

        return await media_for_delivery(session, settings, bot, chat_id, payload)

    async with sessions() as session, session.begin():
        row = await session.scalar(select(Outbox).where(Outbox.id == identifier, Outbox.lease_token == lease)
                                   .with_for_update())
        if row is None:
            return
        session.info["transport_settings"] = settings
        session.info["interface_origin"] = origin(settings, row)
        if settings.circles_enabled and row.bot_id is None:
            if is_retired(settings, row) and row.method != "answerPreCheckoutQuery":
                historical = json.loads(keyring.decrypt(row.payload_ciphertext))
                if row.method == "sendMessage" and historical.get("_circles_paid"):
                    from .circles_models import Customer, Order
                    from .interface_transport import payment_notice
                    order = await session.get(Order, historical["_circles_paid"])
                    user = await session.get(Customer, order.customer_id) if order and order.status == "paid" else None
                    if user and user.telegram_id == row.chat_id:
                        receipt = {key: value for key, value in historical.items() if key in {
                            "chat_id", "text", "parse_mode", "reply_markup", "protect_content", "_circles_paid"}}
                        payment_notice(session, settings, keyring, user, receipt)
                row.status, row.last_error_code = "cancelled", "interface_retired"
                row.lease_token = row.lease_until = None
                return
            if not is_retired(settings, row) and row.method not in {"answerPreCheckoutQuery", "answerCallbackQuery"}:
                from .circles_models import Customer
                recipient = await session.scalar(select(Customer).where(Customer.telegram_id == row.chat_id,
                    Customer.is_test == (settings.payment_environment == "test")))
                if recipient and not activated(settings, recipient):
                    row.status, row.last_error_code = "waiting_start", "interface_not_started"
                    row.lease_token = row.lease_until = None
                    return
        bot = await session.get(ManagedBot, row.bot_id) if row.bot_id else None
        if bot and bot.status == "paused":
            finish_outbox(row, keyring, "cancelled")
            return
        # Claim-time FIFO and this final check serialize HTTP requests without an open DB transaction.
        if row.method in ORDERED_METHODS:
            earlier = await session.scalar(select(Outbox.id).where(
                Outbox.id < row.id, Outbox.chat_id == row.chat_id,
                Outbox.bot_id.is_not_distinct_from(row.bot_id),
                func.coalesce(Outbox.interface_bot_id, settings.legacy_interface_bot_id) == origin(settings, row),
                Outbox.method.in_(ORDERED_METHODS),
                Outbox.status.in_(["pending", "processing"]),
                or_(~Outbox.circles_notice, row.circles_notice, Outbox.status == "processing")).limit(1))
            if earlier:
                row.status, row.lease_token, row.lease_until = "pending", None, None
                row.due_at = utcnow() + timedelta(seconds=.5)
                row.attempts -= 1
                return
        token = interface_token(settings, origin(settings, row)) if settings.circles_enabled else settings.interface_bot_token
        if row.bot_id:
            if bot is None or not bot.token_ciphertext or bot.status in {"detached", "detaching", "error"}:
                row.status, row.last_error_code = "dead", "bot_unavailable"
                row.lease_token, row.lease_until = None, None
                return
            token = keyring.decrypt(bot.token_ciphertext)
        if not token:
            row.status, row.last_error_code = "dead", "interface_token_unavailable"
            row.lease_token = row.lease_until = None
            return
        payload = json.loads(keyring.decrypt(row.payload_ciphertext))
        invoice_order = payload.pop("_circles_invoice", None)
        paid_order = payload.pop("_circles_paid", None)
        payment_cleanup = payload.pop("_circles_payment_cleanup", [])
        if invoice_order or paid_order:
            from .circles_models import Customer, Order
            payment_order = await session.scalar(select(Order).join(Customer, Customer.id == Order.customer_id).where(
                Order.id == (invoice_order or paid_order), Customer.telegram_id == row.chat_id,
                Order.is_test == (settings.payment_environment == "test"), Customer.is_test == Order.is_test
            ).with_for_update(of=Order)) if settings.circles_enabled and row.bot_id is None else None
            if (payment_order is None or (invoice_order and (payment_order.status != "pending" or payment_order.cancelled_at))
                    or (paid_order and payment_order.status != "paid")):
                finish_outbox(row, keyring, "cancelled")
                return
            if paid_order and payment_order.invoice_message_ids and origin(settings, payment_order) == origin(settings, row):
                from .payments import enqueue as enqueue_operation
                for message in payment_order.invoice_message_ids:
                    enqueue_operation(session, keyring, None, row.chat_id, "deleteMessage", {
                        "chat_id": row.chat_id, "message_id": message, "_circles_cleanup": True})
                deletions = [item for item in session.new if isinstance(item, Outbox)]
                await session.flush()
                payment_cleanup = [item.id for item in deletions]
                # Keep explicit dependencies: deletion is intentionally outside ordinary screen FIFO.
                row.payload_ciphertext = keyring.encrypt(json.dumps({**payload,
                    "_circles_payment_cleanup": payment_cleanup}))
                payment_order.invoice_message_ids = None
                row.status, row.lease_token, row.lease_until = "pending", None, None
                row.due_at = utcnow() + timedelta(seconds=.1)
                row.attempts -= 1
                return
        if payment_cleanup:
            waiting = await session.scalar(select(Outbox.id).where(
                Outbox.id.in_(payment_cleanup), Outbox.status.in_(("pending", "processing"))).limit(1))
            if waiting:
                row.status, row.lease_token, row.lease_until = "pending", None, None
                row.due_at = utcnow() + timedelta(seconds=.1)
                row.attempts -= 1
                return
        circles_received = payload.pop("_circles_received_at", None)
        media_path = "plain"
        notice = None
        if row.circles_notice:
            from .circles_notices import eligible as circles_notice_eligible

            notice = payload.pop("_circles_notice")
            if notice.get("policy") != 3 and not await circles_notice_eligible(session, settings, row, notice):
                finish_outbox(row, keyring, "cancelled")
                return
        if row.notification_state_id is not None:
            from .buyer_notifications import eligible
            if settings.circles_enabled or not await eligible(session, settings, row, payload):
                finish_outbox(row, keyring, "cancelled")
                return
        queued_method = row.method
        if payload.get("_ui") and row.method != RENDER_METHOD:
            state = await owner_state(session, row.chat_id, lock=True)
            if state is not None and payload["_ui"].get("revision") != ui_data(state).get("revision"):
                finish_outbox(row, keyring, "cancelled")
                return
        if row.method == RENDER_METHOD:
            state = await owner_state(session, row.chat_id, lock=True)
            if state is not None:
                ui = ui_data(state)
                if payload.pop("_notice", False):
                    request_id = payload.pop("_request_id", None)
                    if (ui.get("route") == "connecting" and request_id is not None
                            and request_id == ui.get("request_id") and payload.get("reply_markup")):
                        ui.update(revision=secrets.token_hex(6), pages=[payload["text"]], page=0,
                                  route="menu", markup=payload["reply_markup"])
                        payload = screen_payload(state, row.chat_id, ui)
                    elif ui.get("pages"):
                        # Keep the current form, including pagination, and show the latest result above it.
                        ui["notice"] = payload["text"]
                        ui["revision"] = secrets.token_hex(6)
                        payload = screen_payload(state, row.chat_id, ui)
                        payload["text"] = ui["notice"] + "\n\n" + payload["text"]
                    else:
                        ui.update(revision=secrets.token_hex(6), pages=[payload["text"]], page=0,
                                  markup=payload.get("reply_markup") or {"inline_keyboard": []})
                        payload = screen_payload(state, row.chat_id, ui)
                elif payload.get("_ui", {}).get("revision") != ui.get("revision"):
                    OWNER_RESPONSE.labels("stale").observe(max(0, (utcnow() - row.created_at).total_seconds()))
                    finish_outbox(row, keyring, "cancelled")
                    return
                anchor = None if ui.get("replace_anchor") else ui.get("message_id")
                if type(anchor) is int:
                    payload["message_id"] = anchor
                    row.method = "editMessageText"
                else:
                    row.method = "sendMessage"
            else:
                payload.pop("_notice", None)
                payload.pop("_request_id", None)
                row.method = "sendMessage"
            row.payload_ciphertext = keyring.encrypt(json.dumps(payload))
        screen = payload.pop("_circles_screen", None)
        if screen is not None:
            user = await screen_customer(session, settings, row.chat_id, screen)
            if row.bot_id is not None or not settings.circles_enabled or user is None:
                finish_outbox(row, keyring, "cancelled")
                return
            if screen.get("trial_offer") and user.screen.get("pending", {}).get("id") != identifier:
                finish_outbox(row, keyring, "cancelled")
                return
            row.method, screen_kind, screen_protected = prepare_screen(user.screen, payload, screen)
        keyboard_remove = payload.pop("_circles_keyboard_remove", None)
        if keyboard_remove is not None:
            user = await screen_customer(session, settings, row.chat_id, keyboard_remove)
            if (row.bot_id is not None or not settings.circles_enabled or user is None
                    or user.screen.get("reply_keyboard_remove_id") != row.id):
                finish_outbox(row, keyring, "cancelled")
                return
        cleanup = payload.pop("_circles_cleanup", False)
        if row.method in SEND_METHODS and (screen is not None or queued_method in SEND_METHODS):
            last_reply = select(func.max(Outbox.sent_at)).where(
                Outbox.chat_id == row.chat_id, Outbox.bot_id.is_not_distinct_from(row.bot_id),
                func.coalesce(Outbox.interface_bot_id, settings.legacy_interface_bot_id) == origin(settings, row))
            if settings.circles_enabled and row.bot_id is None:
                last_reply = last_reply.where(Outbox.method.in_(SEND_METHODS))
            last_sent = await session.scalar(last_reply)
            if last_sent and (utcnow() - last_sent).total_seconds() < 1:
                row.status, row.lease_token, row.lease_until = "pending", None, None
                row.due_at = last_sent + timedelta(seconds=1)
                row.attempts -= 1
                return
        if notice and notice.get("policy") == 3:
            from .circles_campaigns import reserve
            decision = await reserve(session, settings, row, notice)
            if decision == "cancel":
                finish_outbox(row, keyring, "cancelled")
                return
            if decision != "send":
                return
            keyboard = payload.get("reply_markup", {}).get("inline_keyboard", [])
            keyboard = [[button for button in buttons if not (
                str(button.get("callback_data", "")).startswith("circles:campaign:")
                and str(button.get("callback_data", "")).endswith(":off"))] for buttons in keyboard]
            payload["reply_markup"] = {"inline_keyboard": [buttons for buttons in keyboard if buttons]}
        method, bot_id, chat_id = row.method, row.bot_id, row.chat_id
        created_at, due_at = row.created_at, row.due_at
        replace_card = payload.pop("_circles_replace", None)
        editable_card = payload.pop("_circles_card", False)
        photo_id = payload.pop("_circles_photo", None)
        author_id = payload.pop("_circles_author", None)
        photo = None
        if photo_id:
            from .circles_models import Author
            photo = await session.scalar(select(Media).join(Author, Author.photo_id == Media.id)
                .where(Media.id == photo_id, Author.id == author_id, Author.resale_allowed,
                       Media.content_type.in_(("image/jpeg", "image/png"))))
        metadata = payload.pop("_ui", None)
        sticker_fallback = payload.pop("_sticker_fallback", None)
        if metadata and metadata.get("started_at"):
            created_at = datetime.fromisoformat(metadata["started_at"])
        media = None
        if method == "sendVideoNote":
            media = await allowed_media(session, bot, chat_id, payload)
            if media is None:
                from .circles_trial import failed
                row.status = "cancelled"
                await failed(session, row, keyring)
                finish_outbox(row, keyring, "cancelled")
                return
    # Remote I/O owns only its lease, never a DB transaction or checked-out DB connection.
    if not await owns_outbox_lease(sessions, identifier, lease):
        return

    def observe_circles(status):
        received = screen.get("started_at") if screen else circles_received
        if received:
            kind = screen_kind if screen else "callback"
            CIRCLES_RESPONSE.labels(kind, status, media_path if status == "sent" else "unknown").observe(
                max(0, (utcnow() - datetime.fromisoformat(received)).total_seconds()))

    async def before_media_send():
        if not await owns_outbox_lease(sessions, identifier, lease):
            return False
        async with sessions() as check:
            current_bot = await check.get(ManagedBot, bot_id) if bot_id else None
            if photo_id:
                from .circles_models import Author
                valid = await check.scalar(select(Media.id).join(Author, Author.photo_id == Media.id).where(
                    Media.id == photo_id, Author.id == author_id, Author.resale_allowed))
            else:
                valid = await allowed_media(check, current_bot, chat_id, payload)
        if valid is None:
            async with sessions() as receipt, receipt.begin():
                item = await receipt.scalar(select(Outbox).where(
                    Outbox.id == identifier, Outbox.lease_token == lease).with_for_update())
                if item:
                    from .circles_trial import failed
                    item.status = "cancelled"
                    await failed(receipt, item, keyring)
                    finish_outbox(item, keyring, "cancelled")
            return False
        return True

    try:
        if photo_id:
            try:
                if photo is None:
                    raise TelegramError("photo_unavailable")
                from .telegram_media import cached_send
                result, media_path = await cached_send(sessions, settings, telegram, keyring, token, method,
                                                       payload, photo, before_media_send)
                if result is None:
                    return
            except TelegramError as exc:
                if exc.code not in {"edit_target_missing", "photo_unavailable", "telegram_rejected"}:
                    raise
                if exc.code == "edit_target_missing":
                    fallback = {key: value for key, value in payload.items() if key != "message_id"}
                    fallback.update(_circles_photo=photo_id, _circles_author=author_id, _circles_replace=replace_card, protect_content=True)
                    fallback_method = "sendPhoto"
                else:
                    fallback = {"chat_id": chat_id, "text": payload["caption"], "parse_mode": "HTML",
                                "reply_markup": payload.get("reply_markup"), "_circles_replace": replace_card, "protect_content": True}
                    fallback_method = "sendMessage"
                if screen is not None:
                    fallback["_circles_screen"] = {**screen, "send_method": fallback_method, "force_send": True}
                async with sessions() as session, session.begin():
                    row = await session.scalar(select(Outbox).where(
                        Outbox.id == identifier, Outbox.lease_token == lease).with_for_update())
                    if row:
                        row.method, row.payload_ciphertext = fallback_method, keyring.encrypt(json.dumps(fallback))
                        row.status, row.lease_token, row.lease_until = "pending", None, None
                return
        elif method == "sendVideoNote" and settings.circles_enabled and bot_id is None:
            from .telegram_media import cached_send
            fields = {"chat_id": chat_id, "protect_content": True}
            if payload.get("reply_markup"):
                fields["reply_markup"] = payload["reply_markup"]
            result, media_path = await cached_send(sessions, settings, telegram, keyring, token, method,
                                                   fields, media, before_media_send)
            if result is None:
                return
        elif method == "sendVideoNote":
            from .media import download_video
            with tempfile.TemporaryFile() as video:
                await download_video(settings, media, video)
                if not await owns_outbox_lease(sessions, identifier, lease):
                    return
                async with sessions() as session:
                    bot = await session.get(ManagedBot, bot_id) if bot_id else None
                    if await allowed_media(session, bot, chat_id, payload) is None:
                        async with sessions() as receipt_session, receipt_session.begin():
                            row = await receipt_session.scalar(select(Outbox).where(
                                Outbox.id == identifier, Outbox.lease_token == lease).with_for_update())
                            if row:
                                from .circles_trial import failed
                                row.status = "cancelled"
                                await failed(receipt_session, row, keyring)
                                finish_outbox(row, keyring, "cancelled")
                        return
                    if bot is not None:
                        token = keyring.decrypt(bot.token_ciphertext)
                fields = {"chat_id": chat_id, "protect_content": True}
                if payload.get("reply_markup"):
                    fields["reply_markup"] = payload["reply_markup"]
                result = await telegram.call(token, method, fields, video=video)
        else:
            try:
                result = await telegram.call(token, method, payload)
            except TelegramError as exc:
                if method == "sendSticker" and sticker_fallback and exc.code == "telegram_rejected":
                    result = await telegram.call(token, "sendMessage", {
                        "chat_id": chat_id, "text": sticker_fallback, "parse_mode": "HTML",
                        "reply_markup": payload.get("reply_markup"),
                    })
                elif cleanup and method == "deleteMessage" and exc.code == "telegram_rejected":
                    try:
                        result = await telegram.call(token, "editMessageReplyMarkup",
                                                     {**payload, "reply_markup": {"inline_keyboard": []}})
                    except TelegramError as markup_error:
                        if markup_error.code != "edit_target_missing":
                            raise
                        result = True
                elif method == "editMessageText" and screen is not None and exc.code == "edit_target_missing":
                    async with sessions() as session, session.begin():
                        row = await session.scalar(select(Outbox).where(
                            Outbox.id == identifier, Outbox.lease_token == lease).with_for_update())
                        if row:
                            original = json.loads(keyring.decrypt(row.payload_ciphertext))
                            original["_circles_screen"]["force_send"] = True
                            row.method = "sendMessage"
                            row.payload_ciphertext = keyring.encrypt(json.dumps(original))
                            row.status, row.lease_token, row.lease_until = "pending", None, None
                    return
                elif method != "editMessageText" or not (metadata or editable_card) or exc.code != "edit_target_missing":
                    raise
                else:
                    # Persist the non-idempotent fallback before sending.
                    async with sessions() as session, session.begin():
                        row = await session.scalar(select(Outbox).where(
                            Outbox.id == identifier, Outbox.lease_token == lease).with_for_update())
                        if row is None:
                            return
                        replace_card = payload.pop("message_id", None) if editable_card else None
                        payload.pop("message_id", None)
                        row.method = method = "sendMessage"
                        if editable_card:
                            payload["protect_content"] = True
                        row.payload_ciphertext = keyring.encrypt(json.dumps(
                            {**payload, "_ui": metadata, "_circles_replace": replace_card}))
                    result = await telegram.call(token, method, payload)
    except TelegramError as exc:
        observe_circles("failed")
        if notice and exc.code == "telegram_forbidden":
            from .circles_models import Customer
            async with sessions() as session, session.begin():
                await session.execute(update(Customer).where(
                    Customer.id == notice["customer_id"], Customer.notice_revision == notice["revision"]
                ).values(delivery_blocked=True, idle_due=None, daily_due=None))
        if exc.code == "telegram_forbidden" and (screen or notice):
            from .circles_analytics import stage
            from .circles_models import Customer
            async with sessions() as session, session.begin():
                blocked = await session.get(Customer, (screen or notice)["customer_id"])
                if blocked:
                    session.info["circles_analytics_enabled"] = settings.circles_analytics_enabled
                    stage(session, blocked, "blocked", key=f"blocked:{identifier}")
        if metadata:
            OWNER_RESPONSE.labels("failed").observe(max(0, (utcnow() - created_at).total_seconds()))
        if method == "sendVideoNote":
            DELIVERY_LAG.labels("failed").observe(max(0, (utcnow() - due_at).total_seconds()))
        raise
    message_id = result.get("message_id") if isinstance(result, dict) else None
    circles_send = screen is not None or keyboard_remove is not None
    if method in SEND_METHODS and (circles_send or metadata or invoice_order or method == "sendDice" or notice and notice.get("policy") == 3) and type(message_id) is not int:
        error_code = ("circles_invoice_message_id_missing" if invoice_order else
                      "dice_message_id_missing" if method == "sendDice" else
                      "circles_message_id_missing" if circles_send else "owner_message_id_missing")
        raise TelegramError(error_code, ambiguous=True)
    async with sessions() as session, session.begin():
        row = await session.scalar(select(Outbox).where(Outbox.id == identifier, Outbox.lease_token == lease)
                                   .with_for_update())
        if row is None:
            return
        session.info["transport_settings"] = settings
        session.info["interface_origin"] = origin(settings, row)
        if invoice_order:
            from .circles_models import Order
            payment_order = await session.get(Order, invoice_order, with_for_update=True)
            payment_order.invoice_message_ids = [*(payment_order.invoice_message_ids or []), message_id]
            if payment_order.cancelled_at:
                from .circles_checkout import remove_buttons
                from .circles_models import Customer
                payment_user = await session.get(Customer, payment_order.customer_id)
                remove_buttons(session, keyring, payment_user, payment_order, [message_id])
        if screen is not None:
            user = await screen_customer(session, settings, chat_id, screen, lock=True)
            if user is not None:
                session.info["circles_analytics_enabled"] = settings.circles_analytics_enabled
                from .circles_trial import delivered
                trial = screen_kind == "video" and await delivered(
                    session, settings, keyring, user, payload.get("circles_clip_id"), identifier, message_id, screen)
                if not trial:
                    await finish_screen(session, keyring, user, identifier, screen, message_id or payload["message_id"],
                                        screen_kind, screen_protected)
                if screen_kind == "video":
                    from .circles_analytics import stage
                    session.info["circles_analytics_enabled"] = settings.circles_analytics_enabled
                    clip_id = payload.get("circles_clip_id")
                    stage(session, user, "delivery", key=f"outbox:{identifier}", clip_id=clip_id)
                    if screen.get("random_operation"):
                        stage(session, user, "random_delivery", key=f"spin:{screen['random_operation']}", clip_id=clip_id)
                if screen.get("trial_offer"):
                    from .circles_analytics import stage
                    session.info["circles_analytics_enabled"] = settings.circles_analytics_enabled
                    stage(session, user, "trial_offer", key=f"trial-offer:{identifier}", clip_id=screen["trial_offer"])
                    user.screen = {**user.screen, "trial_offer_markup": payload.get("reply_markup", {})}
        if keyboard_remove is not None:
            user = await screen_customer(session, settings, chat_id, keyboard_remove, lock=True)
            if user is not None:
                finish_keyboard_remove(session, keyring, user, identifier, message_id)
        if metadata:
            state = await owner_state(session, chat_id, lock=True)
            message_id = message_id or payload.get("message_id")
            if state is not None and type(message_id) is int:
                ui = ui_data(state)
                old = ui.get("message_id")
                ui["message_id"] = message_id
                if metadata.get("revision") == ui.get("revision"):
                    ui.pop("replace_anchor", None)
                retired = [old, *ui.pop("retired_ids", [])]
                save_ui(state, ui)
                for previous in dict.fromkeys(retired):
                    if type(previous) is int and previous != message_id:
                        cleanup_input(session, keyring, chat_id, previous)
            OWNER_RESPONSE.labels("edited" if method == "editMessageText" else "sent").observe(
                max(0, (utcnow() - created_at).total_seconds()))
        if replace_card and method in {"sendMessage", "sendPhoto"} and isinstance(result, dict) and result.get("message_id"):
            from .payments import enqueue as enqueue_operation
            enqueue_operation(session, keyring, None, chat_id, "deleteMessage",
                              {"chat_id": chat_id, "message_id": replace_card})
        if method == "sendVideoNote":
            DELIVERY_LAG.labels("sent").observe(max(0, (utcnow() - due_at).total_seconds()))
        if notice and notice.get("policy") == 3:
            from .circles_campaigns import result as campaign_result
            await campaign_result(session, row, status="sent", message_id=message_id)
        finish_outbox(row, keyring)
    observe_circles("sent")
    observe_operation("media" if method == "sendVideoNote" else "reply" if bot_id is None else "client",
                      max(0, (utcnow() - created_at).total_seconds()))


async def hello_busy(client: httpx.AsyncClient, endpoint: str) -> bool:
    if not endpoint:
        return True
    # Scalar aggregates intentionally propagate a missing product series to an empty result.
    query = ('(max(welcome_oldest_pending_age_seconds{namespace="gramly-welcome",'
             'queue=~"owner|owner_reply|deliveries|approvals|join_activations"}) > bool 5) '
             '+ (max(partners_oldest_pending_age_seconds{namespace="gramly-partners",'
             'queue=~"owner|reply|client|required_delivery|payment_stars"}) > bool 5) '
             '+ (time()-min(welcome_queue_metrics_updated_seconds{namespace="gramly-welcome",kind="active"}) > bool 600) '
             '+ (time()-min(partners_queue_metrics_updated_seconds{namespace="gramly-partners"}) > bool 600)')
    try:
        response = await client.get(endpoint, params={"query": query}, timeout=2)
        data = response.json()
        values = data.get("data", {}).get("result", [])
        return response.status_code != 200 or data.get("status") != "success" or not values or any(
            float(item["value"][1]) != 0 for item in values)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return True


async def update_metrics(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions() as session:
        await session.execute(text("SET LOCAL statement_timeout='2s'"))
        models = (("inbox", InboxEvent, ("pending", "processing")),
                  ("outbox", Outbox, ("pending", "processing")),
                  ("payment_orders", PaymentOrder, ("queued", "creating", "invoice_unknown", "pending")),
                  ("payment_events", PaymentEvent, ("pending",)),
                  ("payment_receipts", PaymentReceipt, ("overpayment", "refund_requested", "refund_unknown", "unmatched")),
                  ("payouts", PayoutRequest, ("approved", "processing", "unknown")))
        for name, model, statuses in models:
            rows = (await session.execute(select(model.status, func.count(), func.min(model.due_at))
                    .where(model.status.in_(statuses))
                    .group_by(model.status))).all()
            states = {status: (count, due) for status, count, due in rows}
            for status in statuses:
                DEPTH.labels(name, status).set(states.get(status, (0, None))[0])
            age_statuses = ("pending", "processing") if name in {"inbox", "outbox"} else statuses
            due = min((states[status][1] for status in age_statuses if status in states and states[status][1]), default=None)
            AGE.labels(name).set(max(0, (utcnow() - due).total_seconds()) if due else 0)
        for name, model, predicate in (("owner", InboxEvent, owner_sources(InboxEvent.source_key)),
                                       ("reply", Outbox, REQUIRED_OWNER_REPLY),
                                       ("client", InboxEvent, InboxEvent.source_key.like("client:%")),
                                       ("required_delivery", Outbox, and_(Outbox.method == "sendVideoNote", REQUIRED_OUTBOX))):
            due = await session.scalar(select(func.min(model.due_at)).where(
                predicate, model.status.in_(["pending", "processing"])))
            AGE.labels(name).set(max(0, (utcnow() - due).total_seconds()) if due else 0)
        urgent_due = await session.scalar(select(func.min(InboxEvent.due_at)).where(
            InboxEvent.source_key.like("payment:%"), InboxEvent.status == "pending"))
        AGE.labels("payment_stars").set(max(0, (utcnow() - urgent_due).total_seconds()) if urgent_due else 0)
        deficit = await session.scalar(select(func.coalesce(func.sum(ContentCycle.target - ContentCycle.assigned), 0))
                                        .where(ContentCycle.status == "pending"))
        CONTENT_DEFICIT.set(deficit)
        METRICS_UPDATED.set_to_current_time()


async def work(settings: Settings, *, stop: asyncio.Event | None = None) -> None:
    keyring = TokenKeyring.parse(settings.token_encryption_keys)
    if not settings.interface_bot_token or not (settings.public_registration_enabled or settings.pilot_owner_ids):
        raise RuntimeError("Configure Partners owner bot and public registration or pilot allowlist before starting worker")
    sessions = build_session_factory(settings)
    sessions.configure(info={"owner_ui_enabled": settings.owner_ui_enabled, "transport_settings": settings})
    engine = sessions.kw["bind"]
    pressure_since: float | None = None
    paused = True
    loop = asyncio.get_running_loop()
    stop = stop if stop is not None else asyncio.Event()
    previous_signals = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    for sig in previous_signals:
        loop.add_signal_handler(sig, stop.set)

    async def pause(seconds: float) -> None:
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    from .media import download_client
    async with httpx.AsyncClient(follow_redirects=False, limits=httpx.Limits(max_connections=4)) as client, download_client() as media_client, httpx.AsyncClient() as financial_client:
        telegram = Telegram(client, settings.telegram_api_base_url, test_environment=settings.telegram_test_environment,
                            media_client=media_client)
        owner_client = httpx.AsyncClient(follow_redirects=False, limits=httpx.Limits(max_connections=2))
        owner_telegram = Telegram(owner_client, settings.telegram_api_base_url,
                                  test_environment=settings.telegram_test_environment)

        async def diagnostics() -> None:
            nonlocal paused, pressure_since
            while not stop.is_set():
                LOOP_HEARTBEAT.labels("diagnostics").set_to_current_time()
                HEARTBEAT.set_to_current_time()
                Path("/tmp/partners-worker-heartbeat").touch()
                busy = await hello_busy(client, settings.hello_pressure_url)
                try:
                    async with sessions() as pressure_session:
                        threshold = utcnow() - timedelta(seconds=5)
                        owner_due = await pressure_session.scalar(select(InboxEvent.id).where(
                            owner_sources(InboxEvent.source_key), InboxEvent.status.in_(["pending", "processing"]),
                            InboxEvent.due_at < threshold).limit(1))
                        reply_due = await pressure_session.scalar(select(Outbox.id).where(
                            REQUIRED_OWNER_REPLY, Outbox.status.in_(["pending", "processing"]),
                            Outbox.due_at < threshold).limit(1))
                        busy = busy or owner_due is not None or reply_due is not None
                except Exception:
                    busy = True
                if busy:
                    paused, pressure_since = True, None
                else:
                    pressure_since = pressure_since or loop.time()
                    paused = loop.time() - pressure_since < 60
                PAUSED.set(int(paused))
                try:
                    async with asyncio.timeout(2.5):
                        await update_metrics(sessions)
                except Exception:
                    logger.warning("partners_metrics_unavailable")
                await pause(10)

        async def runner() -> None:
            cursors: dict[str, str] = {}
            while not stop.is_set():
                worked = False
                LOOP_HEARTBEAT.labels("background").set_to_current_time()
                # Every lane gets a turn; each lane rotates across Telegram bot sources.
                lanes = ((Outbox, process_outbox, "normal"), (InboxEvent, process_inbox, "client"))
                for model, handler, lane in lanes:
                    if stop.is_set():
                        break
                    try:
                        item = await claim(sessions, model, settings.lease_seconds, background_paused=paused,
                                           lane=lane, cursors=cursors, stop=stop)
                        if item:
                            worked = True
                            try:
                                async with asyncio.timeout(settings.lease_seconds - 5):
                                    await handler(sessions, settings, telegram, keyring, *item)
                            except TelegramError as exc:
                                await retry(sessions, model, *item, exc, settings, keyring)
                            except Exception:
                                await retry(sessions, model, *item, TelegramError("worker_failure", retry_after=10,
                                            ambiguous=model is Outbox), settings, keyring)
                    except Exception:
                        logger.warning("partners_worker_dependency_unavailable")
                        await pause(1)
                if not worked:
                    await pause(settings.worker_poll_seconds)

        async def hosted_payments() -> None:
            from gramly_gateways.runtime import loop as gateway_loop

            from .circles_gateways import tick as gateway_tick
            async def tick():
                return await gateway_tick(sessions, settings, keyring, client)
            await gateway_loop(stop, tick)

        async def financial() -> None:
            from . import payments
            while not stop.is_set():
                LOOP_HEARTBEAT.labels("financial").set_to_current_time()
                try:
                    await payments.tick(sessions, settings, telegram, keyring, client=financial_client)
                except Exception:
                    logger.warning("partners_financial_work_unavailable")
                # One bounded provider lane per process leaves shared Crypto Pay capacity for Hello.
                await pause(max(1, settings.worker_poll_seconds))

        async def referrals() -> None:
            from .circles_referrals import tick as referral_tick
            from .crypto_pay import CryptoPay
            rate_due = 0
            while not stop.is_set():
                if settings.circles_enabled and settings.circles_referrals_started_at:
                    refresh = not paused and loop.time() >= rate_due
                    if refresh:
                        rate_due = loop.time() + 60
                    try:
                        await referral_tick(sessions, settings, keyring,
                            CryptoPay(financial_client, settings.crypto_pay_api_token, settings.crypto_pay_api_base_url), refresh=refresh)
                    except Exception:
                        logger.warning("circles_referral_finance_unavailable")
                await pause(10)

        async def domains() -> None:
            from . import buyer, buyer_notifications, circles_notices, circles_random, content
            from .circles_campaigns import PLANNING_INTERVAL_SECONDS
            from .circles_promotions import tick as promotion_tick
            notice_due = 0.0
            promotion_due = 0.0
            while not stop.is_set():
                LOOP_HEARTBEAT.labels("domains").set_to_current_time()
                worked = False
                try:
                    worked = await circles_random.tick(sessions, settings, keyring)
                    worked = await buyer.tick(sessions, settings, keyring) or worked
                    if not paused and not stop.is_set():
                        if settings.circles_enabled:
                            if loop.time() >= promotion_due:
                                promotion_due = loop.time() + 5
                                worked = await promotion_tick(sessions, settings, keyring) or worked
                            if not settings.circles_campaigns_enabled or loop.time() >= notice_due:
                                notice_due = loop.time() + PLANNING_INTERVAL_SECONDS
                                worked = await circles_notices.tick(sessions, settings, keyring) or worked
                        else:
                            worked = await content.tick(sessions) or worked
                            if not stop.is_set():
                                worked = await buyer_notifications.tick(sessions, settings, keyring) or worked
                except Exception:
                    logger.warning("partners_domain_work_unavailable")
                if not worked:
                    await pause(settings.worker_poll_seconds)

        async def housekeeping() -> None:
            from .maintenance import cleanup_tick, terminal_metrics
            from .media_framing import cleanup_cancelled_media
            media_cleanup_at = 0.0
            while not stop.is_set():
                LOOP_HEARTBEAT.labels("housekeeping").set_to_current_time()
                removed = 0
                if not paused:
                    if time.monotonic() >= media_cleanup_at:
                        media_cleanup_at = time.monotonic() + 60
                        try:
                            await cleanup_cancelled_media(sessions, settings)
                        except Exception:
                            logger.warning("partners_cancelled_media_cleanup_unavailable")
                    for queue in ("inbox", "outbox", "sessions"):
                        if paused or stop.is_set():
                            break
                        try:
                            async with asyncio.timeout(2.5):
                                count = await cleanup_tick(sessions, queue)
                            RETENTION_UPDATED.labels(queue).set_to_current_time()
                            RETENTION_REMOVED.labels(queue).inc(count)
                            removed += count
                        except Exception:
                            logger.warning("partners_retention_unavailable")
                    try:
                        async with sessions() as session:
                            try:
                                snapshot = await terminal_metrics(session)
                            except HTTPException:
                                await session.commit()
                                raise
                            await session.commit()
                        for queue in ("inbox", "outbox"):
                            for status, count in snapshot[queue].items():
                                DEPTH.labels(queue, status).set(count)
                        TERMINAL_UPDATED.set(datetime.fromisoformat(snapshot["collected_at"]).timestamp())
                    except Exception:
                        logger.warning("partners_terminal_diagnostics_unavailable")
                await pause(1 if removed else 60)

        async def dedicated(lane: str) -> None:
            # Separate media I/O and pre-checkout capacity from interactive owner work.
            cursors: dict[str, str] = {}
            while not stop.is_set():
                LOOP_HEARTBEAT.labels(lane).set_to_current_time()
                worked = False
                handlers = ((InboxEvent, process_inbox), (Outbox, process_outbox)) if lane == "payment" else (
                    ((InboxEvent, process_inbox),) if lane in {"owner", "operation"} else ((Outbox, process_outbox),))
                for model, handler in handlers:
                    if stop.is_set():
                        break
                    try:
                        item = await claim(sessions, model, settings.lease_seconds, lane=lane,
                                           background_paused=paused, cursors=cursors, stop=stop)
                        if item:
                            worked = True
                            try:
                                async with asyncio.timeout(4 if lane == "payment" else settings.lease_seconds - 5):
                                    await handler(sessions, settings, owner_telegram if lane in {"owner", "reply"} else telegram,
                                                  keyring, *item)
                            except TelegramError as exc:
                                await retry(sessions, model, *item, exc, settings, keyring)
                            except Exception:
                                await retry(sessions, model, *item, TelegramError("dedicated_worker_failure", retry_after=1,
                                            ambiguous=model is Outbox and lane in {"media", "reply"}),
                                            settings, keyring)
                    except Exception:
                        logger.warning("partners_dedicated_work_unavailable")
                if not worked:
                    await pause(0.1 if lane in {"payment", "owner", "reply"} else min(.25, settings.worker_poll_seconds))

        try:
            from .circles_analytics import writer as analytics_writer
            async with asyncio.TaskGroup() as tasks:
                workers = [tasks.create_task(coro) for coro in (
                    analytics_writer(settings, stop, lambda: paused),
                    diagnostics(), housekeeping(), financial(), referrals(), hosted_payments(), domains(), dedicated("payment"),
                    dedicated("media"), dedicated("operation"), dedicated("owner"), dedicated("reply"),
                    *(runner() for _ in range(max(1, settings.worker_concurrency - 1))))]
                await stop.wait()
                # A tick entered before stop is admitted work, including its provider reconciliation.
                _, pending = await asyncio.wait(workers, timeout=SHUTDOWN_WARNING_SECONDS)
                if pending:
                    logger.warning("partners_worker_shutdown_still_draining")
                    await asyncio.gather(*pending)
        finally:
            for sig, previous in previous_signals.items():
                loop.remove_signal_handler(sig)
                signal.signal(sig, previous)
            try:
                await owner_client.aclose()
            finally:
                await engine.dispose()


def run() -> None:
    logging.basicConfig(level=logging.WARNING)
    start_http_server(9090)
    asyncio.run(work(get_settings()))


if __name__ == "__main__":
    run()
