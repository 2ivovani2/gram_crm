"""Durable, bounded bot cleanup outside the ordered owner action transaction."""
from __future__ import annotations

import asyncio
import random
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from aiogram.exceptions import TelegramUnauthorizedError
from sqlalchemy import and_, delete, exists, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from .config import get_settings
from .db import independent_session
from .models import (
    AdImpression,
    BotDeletionJob,
    Broadcast,
    BroadcastRecipient,
    ClientMessage,
    Contact,
    DeliveryJob,
    DeliveryOperation,
    DepartureEvent,
    EventLog,
    FlowDelivery,
    GreetingDelivery,
    InboxEvent,
    JoinRequest,
    JoinRequestActivation,
    ManagedBot,
    OwnerNotification,
    RotationRecommendation,
)
from .owner_repository import bot_media_keys
from .retention_stats import register_contacts
from .storage import ObjectStorage

BATCH_SIZE = 200


async def request_bot_deletion(session: AsyncSession, bot_id: int, owner_id: int) -> BotDeletionJob:
    bot = await session.scalar(select(ManagedBot).where(
        ManagedBot.id == bot_id, ManagedBot.owner_id == owner_id,
    ).with_for_update())
    if bot is None:
        raise ValueError("Нет доступа к боту")
    from .setup_access import assert_content_edit_allowed
    await assert_content_edit_allowed(session, bot_id)
    existing = await session.scalar(select(BotDeletionJob).where(BotDeletionJob.bot_id == bot_id))
    if existing is not None:
        return existing
    bot.is_active = False
    bot.deletion_requested_at = datetime.now(UTC)
    job = BotDeletionJob(bot_id=bot.id, owner_id=owner_id, username=bot.username,
                         media_keys=await bot_media_keys(session, bot_id))
    session.add(job)
    await session.flush()
    return job


def deletion_batches(bot_id: int) -> list[tuple[str, Any]]:
    # LIMIT on a globally ordered operation ID can scan every other bot first.
    # Materialize a small bot-local set before ordering/checking dependencies.
    deliveries = (select(FlowDelivery.id).where(FlowDelivery.bot_id == bot_id)
                  .limit(50).cte("cleanup_flows").prefix_with("MATERIALIZED"))
    broadcasts = select(Broadcast.id).where(Broadcast.bot_id == bot_id)
    departures = select(DepartureEvent.id).where(DepartureEvent.bot_id == bot_id)
    child = aliased(DeliveryOperation)
    # Remove dependents before their parent operations (RESTRICT FK).
    operation = select(DeliveryOperation.id).join(
        deliveries, DeliveryOperation.flow_delivery_id == deliveries.c.id,
    ).where(
        ~exists(select(child.id).where(child.depends_on_operation_id == DeliveryOperation.id)),
    ).order_by(DeliveryOperation.id.desc()).limit(BATCH_SIZE)
    empty_flows = select(FlowDelivery.id).where(
        FlowDelivery.bot_id == bot_id,
        ~exists(select(DeliveryOperation.id).where(DeliveryOperation.flow_delivery_id == FlowDelivery.id)),
    ).limit(BATCH_SIZE)
    # Drain empty flows first, so the next materialized set contains actual work.
    result: list[tuple[str, Any]] = [
        ("empty_flows", delete(FlowDelivery).where(FlowDelivery.id.in_(empty_flows)).returning(FlowDelivery.id)),
        ("operations", delete(DeliveryOperation).where(DeliveryOperation.id.in_(operation)).returning(DeliveryOperation.id)),
    ]
    for name, model, predicate in (
        ("broadcast_recipients", BroadcastRecipient, BroadcastRecipient.broadcast_id.in_(broadcasts)),
        ("rotation", RotationRecommendation, RotationRecommendation.departure_id.in_(departures)),
        ("greetings", GreetingDelivery, GreetingDelivery.bot_id == bot_id),
        ("activations", JoinRequestActivation, JoinRequestActivation.bot_id == bot_id),
        ("requests", JoinRequest, JoinRequest.bot_id == bot_id),
        ("messages", ClientMessage, ClientMessage.bot_id == bot_id),
        ("ad_impressions", AdImpression, AdImpression.bot_id == bot_id),
        ("departures", DepartureEvent, DepartureEvent.bot_id == bot_id),
        ("contacts", Contact, Contact.bot_id == bot_id),
        ("inbox", InboxEvent, InboxEvent.bot_id == bot_id),
        ("events", EventLog, EventLog.bot_id == bot_id),
        ("jobs", DeliveryJob, DeliveryJob.bot_id == bot_id),
    ):
        ids = select(model.id).where(predicate).limit(BATCH_SIZE)
        if name == "contacts":
            result.append((name, delete(Contact).where(Contact.id.in_(ids))
                           .returning(Contact.id, Contact.telegram_id, Contact.first_seen_at)))
        else:
            result.append((name, delete(model).where(model.id.in_(ids)).returning(model.id)))
    return result


async def claim_deletion() -> BotDeletionJob | None:
    now = datetime.now(UTC)
    async with independent_session() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        job = await session.scalar(select(BotDeletionJob).where(or_(
            and_(BotDeletionJob.status.in_(("pending", "retry")), BotDeletionJob.available_at <= now),
            and_(BotDeletionJob.status == "processing", BotDeletionJob.lease_expires_at < now),
        )).order_by(BotDeletionJob.available_at, BotDeletionJob.id).with_for_update(skip_locked=True).limit(1))
        if job is not None:
            job.status = "processing"
            job.lease_owner = uuid.uuid4().hex
            job.lease_expires_at = now + timedelta(seconds=90)
        return job


async def _advance(job: BotDeletionJob) -> None:
    from .owner_bot import remove_customer_webhook

    stage = job.stage
    if stage == "webhook":
        async with independent_session() as session:
            bot = await session.get(ManagedBot, job.bot_id)
        if bot is not None:
            if bot.owner_id != job.owner_id or bot.deletion_requested_at is None:
                raise ValueError("Deletion owner changed")
            try:
                async with asyncio.timeout(20):
                    await remove_customer_webhook(bot, get_settings())
            except TelegramUnauthorizedError:
                # An invalid credential has no usable webhook to preserve.
                pass
        stage = "database"
    elif stage == "media":
        # Only entered after the bot's database delete has committed.
        from .media_cleanup import unreferenced_keys

        keys = await unreferenced_keys(job.media_keys)
        async with asyncio.timeout(20):
            await ObjectStorage(get_settings()).delete_many(keys)
        stage = "completed"

    async with independent_session() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout = '5s'"))
        await session.execute(text("SET LOCAL lock_timeout = '1s'"))
        current = await session.scalar(select(BotDeletionJob).where(
            BotDeletionJob.id == job.id, BotDeletionJob.lease_owner == job.lease_owner,
            BotDeletionJob.status == "processing",
        ).with_for_update())
        if current is None:
            return
        if job.stage == "database":
            bot = await session.scalar(select(ManagedBot).where(ManagedBot.id == job.bot_id).with_for_update())
            if bot is None:
                stage = "media"
            else:
                if bot.owner_id != job.owner_id or bot.deletion_requested_at is None:
                    raise ValueError("Deletion owner changed")
                for name, statement in deletion_batches(job.bot_id):
                    if name == "contacts":
                        rows = (await session.execute(statement)).all()
                        registry_key = get_settings().contact_registry_hmac_key
                        if rows and registry_key:
                            await register_contacts(session, [
                                (bot.telegram_id, user_id, seen) for _, user_id, seen in rows
                            ], registry_key)
                        removed = [row[0] for row in rows]
                    else:
                        removed = list(await session.scalars(statement))
                    if removed:
                        break  # One bounded batch per transaction.
                else:
                    await session.execute(delete(ManagedBot).where(ManagedBot.id == job.bot_id))
                    stage = "media"
        current.stage = stage
        current.status = "completed" if stage == "completed" else "pending"
        current.lease_owner = None
        current.lease_expires_at = None
        current.available_at = datetime.now(UTC) + timedelta(seconds=0.25)
        current.error = ""
        current.attempts = 0
        if stage == "completed":
            current.completed_at = datetime.now(UTC)
            current.media_keys = []
            await _notification(session, current, "completed", "Бот удалён из Gramly. Сам Telegram-бот и права каналов не изменены.")


async def _notification(session: AsyncSession, job: BotDeletionJob, result: str, body: str) -> None:
    await session.execute(insert(OwnerNotification).values(
        owner_id=job.owner_id, kind="bot_deletion", dedupe_key=f"bot-delete:{job.id}:{result}",
        payload={"title": "Удаление бота", "body": body}, status="pending", due_at=datetime.now(UTC),
    ).on_conflict_do_nothing(constraint="uq_owner_notification_dedupe"))


async def process_deletion() -> bool:
    job = await claim_deletion()
    if job is None:
        return False
    try:
        await _advance(job)
    except Exception as exc:
        async with independent_session() as session, session.begin():
            current = await session.scalar(select(BotDeletionJob).where(
                BotDeletionJob.id == job.id, BotDeletionJob.lease_owner == job.lease_owner,
                BotDeletionJob.status == "processing",
            ).with_for_update())
            if current is not None:
                current.attempts += 1
                current.status = "failed" if current.attempts >= 8 else "retry"
                current.error = type(exc).__name__[:64]
                current.available_at = datetime.now(UTC) + timedelta(seconds=random.uniform(2, min(300, 2 ** current.attempts)))
                current.lease_owner = None
                current.lease_expires_at = None
                if current.status == "failed":
                    await _notification(session, current, "failed", "Удаление приостановлено из-за ошибки. Обратитесь в поддержку; оставшиеся данные сохранены.")
    return True
