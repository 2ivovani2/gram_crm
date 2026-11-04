from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import secrets
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException
from prometheus_client import Counter, Gauge, start_http_server
from sqlalchemy import and_, case, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from .bot import bot_operation, client_event, connect, enqueue, owner_event
from .config import Settings, get_settings
from .content_models import ContentCycle
from .crypto import TokenKeyring
from .db import build_session_factory
from .models import InboxEvent, ManagedBot, Outbox, Owner, OwnerState, PayoutRequest, utcnow
from .payment_models import PaymentEvent, PaymentOrder, PaymentReceipt
from .telegram import Telegram, TelegramError

DEPTH = Gauge("partners_queue_depth", "Ready durable work", ["queue", "status"])
AGE = Gauge("partners_oldest_pending_age_seconds", "Age of ready durable work", ["queue"])
HEARTBEAT = Gauge("partners_worker_heartbeat_timestamp_seconds", "Worker loop heartbeat")
PAUSED = Gauge("partners_hello_paused", "Background work paused to protect Hello")
METRICS_UPDATED = Gauge("partners_queue_metrics_updated_seconds", "Last successful bounded queue sample")
TERMINAL_UPDATED = Gauge("partners_terminal_metrics_updated_seconds", "Time of cached historical diagnostics")
RETENTION_UPDATED = Gauge("partners_retention_updated_seconds", "Last completed technical retention batch", ["queue"])
RETENTION_REMOVED = Counter("partners_retention_removed_total", "Expired technical records removed", ["queue"])
CONTENT_DEFICIT = Gauge("partners_content_deficit", "Outstanding bundle slots in pending cycles")
logger = logging.getLogger(__name__)
SEND_METHODS = ("sendMessage", "sendPhoto", "sendVideoNote")


def lock_key(value: str) -> int:
    return int.from_bytes(hashlib.sha256(value.encode()).digest()[:8], "big", signed=True)


async def claim(sessions: async_sessionmaker[AsyncSession], model: Any, lease_seconds: int,
                *, background_paused: bool = False, lane: str | None = None,
                cursors: dict[str, str] | None = None) -> tuple[int, str] | None:
    now = utcnow()
    async with sessions() as session, session.begin():
        if model is Outbox:
            # A crash after Telegram accepted a send must never replay the business response blindly.
            expired = select(Outbox.id).where(
                Outbox.status == "processing", Outbox.lease_until < now,
                Outbox.method.in_(SEND_METHODS),
            ).order_by(Outbox.lease_until, Outbox.id).limit(100).with_for_update(skip_locked=True).cte("expired_sends")
            await session.execute(update(Outbox).where(Outbox.id.in_(select(expired.c.id))).values(
                status="unknown", last_error_code="send_outcome_unknown", lease_token=None, lease_until=None))
        expired_processing = and_(model.status == "processing", model.lease_until < now)
        if model is Outbox:
            expired_processing = and_(expired_processing, Outbox.method.not_in(SEND_METHODS))
        available = or_(and_(model.status == "pending", model.due_at <= now), expired_processing)
        query = select(model).where(available)
        if model is Outbox and lane in {"payment", "normal"}:
            query = query.where(Outbox.method == "answerPreCheckoutQuery" if lane == "payment"
                                else Outbox.method != "answerPreCheckoutQuery")
        if model is Outbox and lane == "normal":
            query = query.where(Outbox.method != "sendVideoNote")
        if model is Outbox and lane == "media":
            query = query.where(Outbox.method == "sendVideoNote")
        if model is Outbox and background_paused:
            query = query.where(Outbox.notification_state_id.is_(None), Outbox.method != "sendVideoNote")
        if model is InboxEvent and background_paused:
            query = query.where(~InboxEvent.source_key.like("client:%"))
        if model is Outbox:
            prior = aliased(Outbox)
            blocked = select(prior.id).where(
                prior.id < Outbox.id, prior.chat_id == Outbox.chat_id,
                prior.bot_id.is_not_distinct_from(Outbox.bot_id),
                prior.method.in_(SEND_METHODS), prior.status.in_(["pending", "processing"]),
            ).exists()
            source = func.concat(func.coalesce(Outbox.bot_id, 0), ":", Outbox.chat_id)
            after = (cursors or {}).get("outbox", "")
            query = query.where(or_(Outbox.method.not_in(SEND_METHODS), ~blocked))
            query = query.order_by((Outbox.method != "answerPreCheckoutQuery"),
                                   Outbox.notification_state_id.is_not(None),
                                   case((source > after, 0), else_=1), source,
                                   (Outbox.method != "deleteMessage"), model.due_at, model.id)
        else:
            if lane:
                query = query.where(InboxEvent.source_key == "owner" if lane == "owner"
                                    else InboxEvent.source_key.like(f"{lane}:%"))
            after = (cursors or {}).get(lane or "all", "")
            source = case((InboxEvent.source_key == "owner", func.concat("owner:", InboxEvent.actor_telegram_id)),
                          else_=InboxEvent.source_key)
            priority = case((InboxEvent.source_key == "owner", 0),
                            (InboxEvent.source_key.like("operation:%"), 1), else_=2)
            query = query.order_by(*([priority] if lane is None else []),
                                   case((source > after, 0), else_=1),
                                   source, model.due_at, model.id)
        row = await session.scalar(query.limit(1).with_for_update(skip_locked=True))
        if row is None:
            return None
        row.status, row.lease_token = "processing", secrets.token_hex(16)
        row.lease_until = now + timedelta(seconds=lease_seconds)
        row.attempts += 1
        if model is InboxEvent and cursors is not None:
            cursors[lane or "all"] = (f"owner:{row.actor_telegram_id}" if row.source_key == "owner" else row.source_key)
        elif model is Outbox and cursors is not None:
            cursors["outbox"] = f"{row.bot_id or 0}:{row.chat_id}"
        return row.id, row.lease_token


async def retry(sessions: async_sessionmaker[AsyncSession], model: Any, identifier: int, lease: str,
                exc: TelegramError, settings: Settings, keyring: TokenKeyring) -> None:
    async with sessions() as session, session.begin():
        row = await session.scalar(select(model).where(model.id == identifier, model.lease_token == lease)
                                   .with_for_update())
        if row is None:
            return
        row.last_error_code = exc.code
        row.lease_until, row.lease_token = None, None
        if exc.ambiguous:
            row.status = "unknown" if model is Outbox else "dead"
        elif exc.retry_after is not None and row.attempts < settings.max_attempts:
            row.status = "pending"
            row.due_at = utcnow() + timedelta(seconds=max(exc.retry_after, min(300, 2**row.attempts)) + random.random())
        else:
            row.status = "dead"
        if model is InboxEvent and row.status == "dead":
            row.payload_ciphertext = keyring.encrypt("{}")
            row.finished_at = utcnow()
            if (row.source_key == "owner" or row.source_key.startswith("operation:onboard:")) and settings.owner_allowed(row.actor_telegram_id):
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
                        enqueue(session, keyring, owner.telegram_id,
                                f"⚠️ Боту <b>{html.escape(bot.title)}</b> нужно внимание. "
                                "Проверьте состояние в кабинете. При отзыве токена подключите его заново через выбор ПП.")


async def process_inbox(sessions: async_sessionmaker[AsyncSession], settings: Settings, telegram: Telegram,
                        keyring: TokenKeyring, identifier: int, lease: str) -> None:
    async with sessions() as session, session.begin():
        row = await session.scalar(select(InboxEvent).where(InboxEvent.id == identifier,
                                   InboxEvent.lease_token == lease).with_for_update())
        if row is None:
            return
        if row.actor_telegram_id is not None and row.source_key == "owner":
            locked = await session.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"),
                                          {"key": lock_key(f"partners:owner:{row.actor_telegram_id}")})
            earlier = await session.scalar(select(InboxEvent.id).where(
                InboxEvent.source_key == "owner", InboxEvent.actor_telegram_id == row.actor_telegram_id,
                InboxEvent.id < row.id, InboxEvent.status.in_(["pending", "processing"]),
            ).limit(1))
            if not locked or earlier:
                row.status, row.lease_token, row.lease_until = "pending", None, None
                row.due_at = utcnow() + timedelta(seconds=0.5)
                row.attempts -= 1
                return
        payload = json.loads(keyring.decrypt(row.payload_ciphertext))
        if row.source_key.startswith("payment:"):
            from .payments import process_update
            realm = row.source_key.split(":")[2]
            ingress_is_test = (realm == "test" if realm in {"test", "live"}
                               else settings.telegram_test_environment)
            await process_update(session, settings, keyring, payload, bot_id=row.bot_id,
                                 ingress_is_test=ingress_is_test)
        elif row.source_key == "owner":
            await owner_event(session, settings, keyring, telegram, payload)
        elif payload.get("kind") == "connect_token" and row.source_key.startswith("operation:onboard:"):
            owner = await session.get(Owner, payload.get("owner_id"))
            if owner and settings.owner_allowed(owner.telegram_id):
                state = OwnerState(owner_id=owner.id, program_id=payload.get("program_id"), step="token", revision=1)
                await connect(session, settings, keyring, telegram, owner, state, payload.get("token", ""))
        elif row.source_key.startswith("operation:"):
            await bot_operation(session, settings, keyring, telegram, row, payload)
        else:
            await client_event(session, settings, keyring, row, payload)
        row.status, row.finished_at = "done", utcnow()
        row.lease_token, row.lease_until = None, None
        # Keep the deduplication receipt without retaining completed token-bearing updates.
        row.payload_ciphertext = keyring.encrypt("{}")


async def process_outbox(sessions: async_sessionmaker[AsyncSession], settings: Settings, telegram: Telegram,
                         keyring: TokenKeyring, identifier: int, lease: str) -> None:
    async with sessions() as session, session.begin():
        row = await session.scalar(select(Outbox).where(Outbox.id == identifier, Outbox.lease_token == lease)
                                   .with_for_update())
        if row is None:
            return
        bot = await session.get(ManagedBot, row.bot_id) if row.bot_id else None
        if bot and bot.status == "paused":
            row.status = "cancelled"
            row.lease_token, row.lease_until = None, None
            row.payload_ciphertext = keyring.encrypt("{}")
            return
        locked = row.method == "answerPreCheckoutQuery" or await session.scalar(
            text("SELECT pg_try_advisory_xact_lock(:key)"),
            {"key": lock_key(f"partners:send:{row.bot_id}:{row.chat_id}")})
        if not locked:
            row.status, row.lease_token, row.lease_until = "pending", None, None
            row.due_at = utcnow() + timedelta(seconds=0.5)
            row.attempts -= 1
            return
        if row.method in SEND_METHODS:
            earlier = await session.scalar(select(Outbox).where(
                Outbox.id < row.id, Outbox.chat_id == row.chat_id, Outbox.bot_id == row.bot_id,
                Outbox.method.in_(SEND_METHODS), Outbox.status.in_(["pending", "processing"]),
            ).order_by(Outbox.id).limit(1))
            if earlier:
                row.status, row.lease_token, row.lease_until = "pending", None, None
                row.due_at = max(utcnow() + timedelta(seconds=0.5), earlier.due_at)
                row.attempts -= 1
                return
            last_sent = await session.scalar(select(func.max(Outbox.sent_at)).where(
                Outbox.chat_id == row.chat_id, Outbox.bot_id == row.bot_id))
            if last_sent and (utcnow() - last_sent).total_seconds() < 1:
                row.status, row.lease_token, row.lease_until = "pending", None, None
                row.due_at = last_sent + timedelta(seconds=1)
                row.attempts -= 1
                return
        token = settings.interface_bot_token
        if row.bot_id:
            if bot is None or not bot.token_ciphertext or bot.status in {"detached", "detaching", "error"}:
                row.status, row.last_error_code = "dead", "bot_unavailable"
                return
            token = keyring.decrypt(bot.token_ciphertext)
        payload = json.loads(keyring.decrypt(row.payload_ciphertext))
        if row.notification_state_id is not None:
            from .buyer_notifications import eligible
            if not await eligible(session, settings, row, payload):
                row.status, row.lease_token, row.lease_until = "cancelled", None, None
                row.payload_ciphertext = keyring.encrypt("{}")
                return
        if row.method == "sendVideoNote":
            from .buyer import media_for_delivery
            from .media import download_video
            media = await media_for_delivery(session, settings, bot, row.chat_id, payload)
            if media is None:
                row.status, row.lease_token, row.lease_until = "cancelled", None, None
                row.payload_ciphertext = keyring.encrypt("{}")
                return
            with tempfile.TemporaryFile() as video:
                await download_video(settings, media, video)
                # Downloads yield to other tasks; verify access again at the actual send boundary.
                bot_identifier, chat_identifier = row.bot_id, row.chat_id
                session.expire_all()
                bot = await session.get(ManagedBot, bot_identifier)
                if await media_for_delivery(session, settings, bot, chat_identifier, payload) is None:
                    row = await session.get(Outbox, identifier)
                    row.status, row.lease_token, row.lease_until = "cancelled", None, None
                    row.payload_ciphertext = keyring.encrypt("{}")
                    return
                token = keyring.decrypt(bot.token_ciphertext)
                await telegram.call(token, "sendVideoNote", {"chat_id": payload["chat_id"], "protect_content": True},
                                    video=video)
                row = await session.get(Outbox, identifier)
        else:
            await telegram.call(token, row.method, payload)
        row.status, row.sent_at = "sent", utcnow()
        row.lease_token, row.lease_until = None, None
        row.payload_ciphertext = keyring.encrypt("{}")


async def hello_busy(client: httpx.AsyncClient, endpoint: str) -> bool:
    if not endpoint:
        return True
    query = ('(max(welcome_oldest_pending_age_seconds{namespace="gramly-welcome",'
             'queue=~"owner|owner_reply|deliveries|approvals|join_activations"}) > bool 5) '
             '+ (time()-max(welcome_queue_metrics_updated_seconds{namespace="gramly-welcome",kind="active"}) > bool 600)')
    try:
        response = await client.get(endpoint, params={"query": query}, timeout=2)
        data = response.json()
        values = data.get("data", {}).get("result", [])
        return response.status_code != 200 or data.get("status") != "success" or not values or any(
            float(item["value"][1]) != 0 for item in values)
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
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
        urgent_due = await session.scalar(select(func.min(InboxEvent.due_at)).where(
            InboxEvent.source_key.like("payment:%"), InboxEvent.status == "pending"))
        AGE.labels("payment_stars").set(max(0, (utcnow() - urgent_due).total_seconds()) if urgent_due else 0)
        deficit = await session.scalar(select(func.coalesce(func.sum(ContentCycle.target - ContentCycle.assigned), 0))
                                        .where(ContentCycle.status == "pending"))
        CONTENT_DEFICIT.set(deficit)
        METRICS_UPDATED.set_to_current_time()


async def work(settings: Settings) -> None:
    keyring = TokenKeyring.parse(settings.token_encryption_keys)
    if not settings.interface_bot_token or not (settings.public_registration_enabled or settings.pilot_owner_ids):
        raise RuntimeError("Configure Partners owner bot and public registration or pilot allowlist before starting worker")
    sessions = build_session_factory(settings)
    engine = sessions.kw["bind"]
    pressure_since: float | None = None
    paused = True
    loop = asyncio.get_running_loop()
    async with httpx.AsyncClient(follow_redirects=False, limits=httpx.Limits(max_connections=4)) as client:
        telegram = Telegram(client, settings.telegram_api_base_url, test_environment=settings.telegram_test_environment)

        async def diagnostics() -> None:
            nonlocal paused, pressure_since
            while True:
                HEARTBEAT.set_to_current_time()
                Path("/tmp/partners-worker-heartbeat").touch()
                busy = await hello_busy(client, settings.hello_pressure_url)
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
                await asyncio.sleep(10)

        async def runner() -> None:
            cursors: dict[str, str] = {}
            while True:
                worked = False
                # Every lane gets a turn; each lane rotates across Telegram bot sources.
                lanes = ((Outbox, process_outbox, "normal"), (InboxEvent, process_inbox, "owner"),
                                             (InboxEvent, process_inbox, "operation"), (InboxEvent, process_inbox, "client"))
                for model, handler, lane in lanes:
                    try:
                        item = await claim(sessions, model, settings.lease_seconds, background_paused=paused,
                                           lane=lane, cursors=cursors)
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
                        await asyncio.sleep(1)
                if not worked:
                    await asyncio.sleep(settings.worker_poll_seconds)

        async def financial() -> None:
            from . import payments
            while True:
                try:
                    await payments.tick(sessions, settings, telegram, keyring)
                except Exception:
                    logger.warning("partners_financial_work_unavailable")
                # One bounded provider lane per process leaves shared Crypto Pay capacity for Hello.
                await asyncio.sleep(max(1, settings.worker_poll_seconds))

        async def domains() -> None:
            from . import buyer, buyer_notifications, content
            while True:
                worked = False
                try:
                    worked = await buyer.tick(sessions, settings, keyring)
                    if not paused:
                        worked = await content.tick(sessions) or worked
                        worked = await buyer_notifications.tick(sessions, settings, keyring) or worked
                except Exception:
                    logger.warning("partners_domain_work_unavailable")
                if not worked:
                    await asyncio.sleep(settings.worker_poll_seconds)

        async def housekeeping() -> None:
            from .maintenance import cleanup_tick, terminal_metrics
            while True:
                removed = 0
                if not paused:
                    for queue in ("inbox", "outbox", "sessions"):
                        if paused:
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
                await asyncio.sleep(1 if removed else 60)

        async def dedicated(lane: str) -> None:
            # Separate media I/O and pre-checkout capacity from interactive owner work.
            cursors: dict[str, str] = {}
            while True:
                if lane == "media" and paused:
                    await asyncio.sleep(settings.worker_poll_seconds)
                    continue
                worked = False
                handlers = ((InboxEvent, process_inbox), (Outbox, process_outbox)) if lane == "payment" else (
                    (Outbox, process_outbox),)
                for model, handler in handlers:
                    try:
                        item = await claim(sessions, model, settings.lease_seconds, lane=lane,
                                           background_paused=paused, cursors=cursors)
                        if item:
                            worked = True
                            try:
                                async with asyncio.timeout(4 if lane == "payment" else settings.lease_seconds - 5):
                                    await handler(sessions, settings, telegram, keyring, *item)
                            except TelegramError as exc:
                                await retry(sessions, model, *item, exc, settings, keyring)
                            except Exception:
                                await retry(sessions, model, *item, TelegramError("dedicated_worker_failure", retry_after=1,
                                            ambiguous=lane == "media"),
                                            settings, keyring)
                    except Exception:
                        logger.warning("partners_dedicated_work_unavailable")
                if not worked:
                    await asyncio.sleep(0.1)

        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(diagnostics())
                tasks.create_task(housekeeping())
                tasks.create_task(financial())
                tasks.create_task(domains())
                tasks.create_task(dedicated("payment"))
                tasks.create_task(dedicated("media"))
                for _ in range(max(1, settings.worker_concurrency - 1)):
                    tasks.create_task(runner())
        finally:
            await engine.dispose()


def run() -> None:
    logging.basicConfig(level=logging.WARNING)
    start_http_server(9090)
    asyncio.run(work(get_settings()))


if __name__ == "__main__":
    run()
