from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import Select, and_, case, func, or_, select, text, true, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from .inbox_policy import CLIENT_URGENT_SQL, client_actor_id
from .models import (
    Channel,
    Contact,
    DeliveryOperation,
    GreetingDelivery,
    InboxEvent,
    InboxReceipt,
    InboxSource,
    JoinRequest,
    JoinRequestActivation,
    ManagedBot,
    OwnerNotification,
    QueueStatus,
    RotationRecommendation,
    ViewAnalysisRequest,
    WelcomeMedia,
    WelcomeMessageVersion,
)


@dataclass(frozen=True)
class BotWebhookIdentity:
    id: int
    public_id: uuid.UUID
    path_secret: str
    webhook_secret: str


@dataclass(frozen=True)
class DeliveryContext:
    delivery: GreetingDelivery
    bot: ManagedBot
    channel: Channel
    contact: Contact
    version: WelcomeMessageVersion
    media: list[WelcomeMedia]


@dataclass(frozen=True)
class JoinRequestContext:
    request: JoinRequest
    bot: ManagedBot
    channel: Channel
    contact: Contact


async def find_active_bot(session: AsyncSession, public_id: uuid.UUID) -> BotWebhookIdentity | None:
    row = (
        await session.execute(
            select(
                ManagedBot.id,
                ManagedBot.public_id,
                ManagedBot.path_secret,
                ManagedBot.webhook_secret,
            ).where(ManagedBot.public_id == public_id, ManagedBot.is_active.is_(True))
        )
    ).one_or_none()
    return BotWebhookIdentity(*row) if row else None


async def insert_inbox_event(
    session: AsyncSession,
    *,
    source_key: str,
    update_id: int,
    payload: dict[str, Any],
    bot_id: int | None,
) -> bool:
    from .owner_actions import owner_actor_id

    available_at = datetime.now(UTC)
    # Serialize replay with atomic receipt creation/raw-history removal.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                          {"key": "inbox:" + source_key + ":" + str(update_id)})
    if await session.scalar(select(InboxReceipt.update_id).where(
        InboxReceipt.source_key == source_key, InboxReceipt.update_id == update_id,
        InboxReceipt.expires_at > available_at,
    )) is not None:
        # Keep the existing synchronous-commit acknowledgement on a duplicate.
        await session.execute(update(InboxSource).where(InboxSource.source_key == source_key)
                              .values(pending_count=InboxSource.pending_count))
        return False
    await session.execute(
        insert(InboxSource)
        .values(source_key=source_key, bot_id=bot_id)
        .on_conflict_do_nothing(index_elements=[InboxSource.source_key])
    )
    statement = (
        insert(InboxEvent)
        .values(
            source_key=source_key,
            update_id=update_id,
            payload=payload,
            bot_id=bot_id,
            actor_id=owner_actor_id(payload) if bot_id is None else client_actor_id(payload),
            available_at=available_at,
        )
        .on_conflict_do_nothing(constraint="uq_inbox_source_update")
        .returning(InboxEvent.id)
    )
    inserted = (await session.scalar(statement)) is not None
    # Even a duplicate writes WAL. A preceding timed-out synchronous COMMIT
    # may have persisted only on the primary; a read-only duplicate transaction
    # would otherwise acknowledge it without waiting for the replica.
    await session.execute(
        update(InboxSource)
        .where(InboxSource.source_key == source_key)
        .values(
            pending_count=InboxSource.pending_count + int(inserted),
            next_available_at=func.least(
                func.coalesce(InboxSource.next_available_at, available_at),
                available_at,
            ) if inserted else InboxSource.next_available_at,
        )
    )
    return inserted


def _inbox_source_claim_query(now: datetime) -> Select[tuple[InboxSource]]:
    return (
        select(InboxSource)
        .where(
            InboxSource.pending_count > 0,
            InboxSource.next_available_at.is_not(None),
            InboxSource.next_available_at <= now,
        )
        .order_by(InboxSource.last_claimed_at, InboxSource.source_key)
        .with_for_update(of=InboxSource, skip_locked=True)
    )


def _inbox_claim_query(now: datetime, source_key: str) -> Select[tuple[InboxEvent]]:
    query = (
        select(InboxEvent)
        .where(
            InboxEvent.source_key == source_key,
            InboxEvent.status.in_((QueueStatus.PENDING.value, QueueStatus.RETRY.value)),
            InboxEvent.available_at <= now,
        )
        .order_by(InboxEvent.available_at, InboxEvent.id)
        .with_for_update(of=InboxEvent, skip_locked=True)
    )
    if source_key == "view":
        query = query.where(_view_actor_is_next())
    else:
        query = query.where(or_(InboxEvent.bot_id.is_(None), _client_actor_is_next()))
    return query


def _client_actor_is_next() -> ColumnElement[bool]:
    earlier = aliased(InboxEvent)
    return or_(InboxEvent.actor_id.is_(None), ~select(earlier.id).where(
        earlier.bot_id.is_not(None), earlier.source_key == InboxEvent.source_key,
        earlier.actor_id == InboxEvent.actor_id, earlier.update_id < InboxEvent.update_id,
        earlier.status.in_(("pending", "retry", "processing")),
    ).exists())


def _view_actor_is_next() -> ColumnElement[bool]:
    earlier = aliased(InboxEvent)
    return ~select(earlier.id).where(
        InboxEvent.actor_id.is_not(None),
        earlier.source_key == "view",
        earlier.bot_id.is_(None),
        earlier.actor_id == InboxEvent.actor_id,
        earlier.update_id < InboxEvent.update_id,
        earlier.status.in_(("pending", "retry", "processing")),
    ).exists()


def _inbox_next_available_query(source_key: str) -> Select[tuple[datetime]]:
    return select(func.min(InboxEvent.available_at)).where(
        InboxEvent.source_key == source_key,
        InboxEvent.status.in_((QueueStatus.PENDING.value, QueueStatus.RETRY.value)),
    )


def _expired_inbox_claim_query(now: datetime) -> Select[tuple[InboxEvent]]:
    return (
        select(InboxEvent)
        .where(
            InboxEvent.status == QueueStatus.PROCESSING.value,
            InboxEvent.lease_expires_at < now,
        )
        .order_by(InboxEvent.lease_expires_at, InboxEvent.id)
        .with_for_update(of=InboxEvent, skip_locked=True)
    )


async def claim_inbox_batch(
    session: AsyncSession, *, worker_id: str, limit: int, lease_seconds: int,
    include_owner: bool = True, include_view: bool = False, only_view: bool = False,
    prioritize_clients: bool = True,
) -> list[InboxEvent]:
    now = datetime.now(UTC)
    async with session.begin():
        # Recover expired leases separately so the hot pending path can use a
        # narrow partial index without an expensive OR across queue states.
        expired_query = _expired_inbox_claim_query(now).where(
            or_(InboxEvent.bot_id.is_(None), _client_actor_is_next()))
        source_query = _inbox_source_claim_query(now)
        if only_view:
            expired_query = expired_query.where(InboxEvent.source_key == "view", _view_actor_is_next())
            source_query = source_query.where(InboxSource.source_key == "view")
        elif not include_owner:
            if include_view:
                expired_query = expired_query.where(
                    (InboxEvent.bot_id.is_not(None)) | (InboxEvent.source_key == "view")
                )
                source_query = source_query.where(
                    (InboxSource.bot_id.is_not(None)) | (InboxSource.source_key == "view")
                )
            else:
                expired_query = expired_query.where(InboxEvent.bot_id.is_not(None))
                source_query = source_query.where(InboxSource.bot_id.is_not(None))
        elif not include_view:
            expired_query = expired_query.where(InboxEvent.source_key != "view")
            source_query = source_query.where(InboxSource.source_key != "view")
        events = list((await session.scalars(expired_query.limit(limit))).all())
        remaining = limit - len(events)
        if remaining:
            # Lock one tiny source row, rotate it to the back of the scheduler,
            # then use the source-key partial index for a bounded event slice.
            # Other workers skip this source and claim the next one, preserving
            # fairness without scanning or joining the growing inbox.
            source = await session.scalar(source_query.limit(1))
            if source is not None:
                source_events = []
                if prioritize_clients and source.bot_id is not None:
                    source_events = list((await session.scalars(
                        _inbox_claim_query(now, source.source_key).where(InboxEvent.bot_id.is_not(None), text(CLIENT_URGENT_SQL))
                        .limit(max(1, remaining - 1)))).all())
                # Keep a FIFO slot for membership work, preserving per-actor order and progress.
                if len(source_events) < remaining:
                    source_events.extend((await session.scalars(
                        _inbox_claim_query(now, source.source_key)
                        .where(InboxEvent.id.not_in([event.id for event in source_events]))
                        .limit(remaining - len(source_events)))).all())
                events.extend(source_events)
                source.pending_count = max(0, source.pending_count - len(source_events))
                if source.pending_count == 0:
                    source.pending_count = 0
                    source.next_available_at = None
                elif len(source_events) < remaining:
                    source.next_available_at = await session.scalar(
                        _inbox_next_available_query(source.source_key)
                    )
                    if source.next_available_at is None:
                        source.pending_count = 0
                source.last_claimed_at = now
        lease_until = now + timedelta(seconds=lease_seconds)
        for event in events:
            event.status = QueueStatus.PROCESSING.value
            event.lease_owner = worker_id
            event.lease_expires_at = lease_until
            event.attempts += 1
    return events


async def finish_inbox_event(session: AsyncSession, event_id: int, worker_id: str) -> bool:
    return bool(await finish_inbox_events(session, [event_id], worker_id))


async def finish_inbox_events(session: AsyncSession, event_ids: list[int], worker_id: str) -> int:
    if not event_ids:
        return 0
    result = await session.execute(
        update(InboxEvent)
        .where(
            InboxEvent.id.in_(event_ids),
            InboxEvent.status == QueueStatus.PROCESSING.value,
            InboxEvent.lease_owner == worker_id,
        )
        .values(
            status=QueueStatus.COMPLETED.value,
            processed_at=datetime.now(UTC),
            lease_owner=None,
            lease_expires_at=None,
            last_error="",
        )
    )
    return int(cast(CursorResult[tuple[int]], result).rowcount)


async def retry_inbox_event(
    session: AsyncSession,
    event: InboxEvent,
    worker_id: str,
    error: str,
    max_attempts: int,
) -> None:
    dead = event.attempts >= max_attempts
    base_delay = min(300, 2 ** min(event.attempts, 8))
    delay = base_delay + secrets.randbelow(max(1, base_delay // 2 + 1))
    available_at = datetime.now(UTC) + timedelta(seconds=delay)
    result = await session.execute(
        update(InboxEvent)
        .where(InboxEvent.id == event.id, InboxEvent.lease_owner == worker_id)
        .values(
            status=QueueStatus.DEAD.value if dead else QueueStatus.RETRY.value,
            available_at=available_at,
            lease_owner=None,
            lease_expires_at=None,
            last_error=error[:500],
        )
    )
    changed = cast(CursorResult[tuple[int]], result).rowcount
    if dead and changed and event.source_key == "view":
        await session.execute(update(ViewAnalysisRequest).where(
            ViewAnalysisRequest.update_id == event.update_id,
            ViewAnalysisRequest.status == "processing",
            ViewAnalysisRequest.attempt_number <= event.attempts,
        ).values(status="failed", completed_at=datetime.now(UTC)))
    if not dead and changed:
        await session.execute(
            update(InboxSource)
            .where(InboxSource.source_key == event.source_key)
            .values(
                pending_count=InboxSource.pending_count + 1,
                next_available_at=func.least(
                    func.coalesce(InboxSource.next_available_at, available_at),
                    available_at,
                ),
            )
        )
    await session.commit()


async def claim_delivery_batch(
    session: AsyncSession, *, worker_id: str, limit: int, lease_seconds: int
) -> list[GreetingDelivery]:
    now = datetime.now(UTC)
    eligible = or_(
        and_(GreetingDelivery.status.in_(("scheduled", "retry")), GreetingDelivery.due_at <= now),
        and_(GreetingDelivery.status == "processing", GreetingDelivery.lease_expires_at < now),
    )
    async with session.begin():
        ranked = (
            select(
                GreetingDelivery.id,
                func.row_number()
                .over(
                    partition_by=GreetingDelivery.bot_id,
                    order_by=(GreetingDelivery.due_at, GreetingDelivery.id),
                )
                .label("bot_rank"),
            )
            .where(eligible)
            .subquery()
        )
        deliveries = list(
            (
                await session.scalars(
                    select(GreetingDelivery)
                    .join(ranked, ranked.c.id == GreetingDelivery.id)
                    .where(ranked.c.bot_rank <= 3, eligible)
                    .order_by(GreetingDelivery.due_at, GreetingDelivery.id)
                    .limit(limit)
                    .with_for_update(of=GreetingDelivery, skip_locked=True)
                )
            ).all()
        )
        lease_until = now + timedelta(seconds=lease_seconds)
        for delivery in deliveries:
            delivery.status = "processing"
            delivery.lease_owner = worker_id
            delivery.lease_expires_at = lease_until
            delivery.attempts += 1
    return deliveries


async def load_delivery_context(session: AsyncSession, delivery_id: int) -> DeliveryContext | None:
    delivery = await session.get(GreetingDelivery, delivery_id)
    if delivery is None or delivery.version_id is None:
        return None
    bot = await session.get(ManagedBot, delivery.bot_id)
    channel = await session.get(Channel, delivery.channel_id)
    contact = await session.get(Contact, delivery.contact_id)
    version = await session.get(WelcomeMessageVersion, delivery.version_id)
    if bot is None or channel is None or contact is None or version is None:
        return None
    media = list(
        (
            await session.scalars(
                select(WelcomeMedia)
                .where(WelcomeMedia.version_id == version.id)
                .order_by(WelcomeMedia.position, WelcomeMedia.id)
            )
        ).all()
    )
    return DeliveryContext(delivery, bot, channel, contact, version, media)


async def defer_delivery(
    session: AsyncSession, delivery_id: int, worker_id: str, *, delay_seconds: int, error: str
) -> None:
    await session.execute(
        update(GreetingDelivery)
        .where(GreetingDelivery.id == delivery_id, GreetingDelivery.lease_owner == worker_id)
        .values(
            status="retry",
            due_at=datetime.now(UTC) + timedelta(seconds=max(1, delay_seconds)),
            lease_owner=None,
            lease_expires_at=None,
            error=error[:500],
        )
    )
    await session.commit()


async def finish_delivery(
    session: AsyncSession,
    delivery_id: int,
    worker_id: str,
    *,
    success: bool,
    error: str = "",
) -> bool:
    now = datetime.now(UTC)
    contact_id = await session.scalar(
        update(GreetingDelivery)
        .where(
            GreetingDelivery.id == delivery_id,
            GreetingDelivery.status == "processing",
            GreetingDelivery.lease_owner == worker_id,
        )
        .values(
            status="sent" if success else "failed",
            sent_at=now if success else None,
            error=error[:500],
            lease_owner=None,
            lease_expires_at=None,
        )
        .returning(GreetingDelivery.contact_id)
    )
    if contact_id is None:
        await session.commit()
        return False
    await session.execute(
        update(Contact)
        .where(Contact.id == contact_id)
        .values(
            delivery_status="live" if success else "dead",
            last_delivery_at=now,
            last_error="" if success else error[:500],
        )
    )
    await session.commit()
    return True


async def claim_join_request_batch(
    session: AsyncSession, *, worker_id: str, limit: int, lease_seconds: int
) -> list[JoinRequest]:
    now = datetime.now(UTC)
    eligible = or_(
        and_(JoinRequest.status == "scheduled", JoinRequest.due_at <= now),
        and_(JoinRequest.status == "processing", JoinRequest.lease_expires_at < now),
    )
    async with session.begin():
        ranked = (
            select(
                JoinRequest.id,
                func.row_number()
                .over(
                    partition_by=JoinRequest.bot_id,
                    order_by=(JoinRequest.due_at, JoinRequest.id),
                )
                .label("bot_rank"),
            )
            .where(eligible)
            .subquery()
        )
        requests = list(
            (
                await session.scalars(
                    select(JoinRequest)
                    .join(ranked, ranked.c.id == JoinRequest.id)
                    .where(ranked.c.bot_rank <= 3, eligible)
                    .order_by(JoinRequest.due_at, JoinRequest.id)
                    .limit(limit)
                    .with_for_update(of=JoinRequest, skip_locked=True)
                )
            ).all()
        )
        lease_until = now + timedelta(seconds=lease_seconds)
        for request in requests:
            request.status = "processing"
            request.lease_owner = worker_id
            request.lease_expires_at = lease_until
            request.attempts += 1
    return requests


async def load_join_request_context(session: AsyncSession, request_id: int) -> JoinRequestContext | None:
    request = await session.get(JoinRequest, request_id)
    if request is None:
        return None
    bot = await session.get(ManagedBot, request.bot_id)
    channel = await session.get(Channel, request.channel_id)
    contact = await session.get(Contact, request.contact_id)
    if bot is None or channel is None or contact is None:
        return None
    return JoinRequestContext(request, bot, channel, contact)


async def defer_join_request(
    session: AsyncSession, request_id: int, worker_id: str, *, delay_seconds: int, error: str
) -> None:
    await session.execute(
        update(JoinRequest)
        .where(JoinRequest.id == request_id, JoinRequest.lease_owner == worker_id)
        .values(
            status="scheduled",
            due_at=datetime.now(UTC) + timedelta(seconds=max(1, delay_seconds)),
            lease_owner=None,
            lease_expires_at=None,
            error=error[:500],
        )
    )
    await session.commit()


async def pause_join_request(session: AsyncSession, request_id: int, worker_id: str) -> None:
    """Return a claimed request to manual pending state when auto-approve is disabled."""
    await session.execute(
        update(JoinRequest)
        .where(JoinRequest.id == request_id, JoinRequest.lease_owner == worker_id)
        .values(
            status="pending",
            due_at=None,
            lease_owner=None,
            lease_expires_at=None,
            error="",
        )
    )
    await session.commit()


async def close_open_join_request(
    session: AsyncSession,
    *,
    channel_id: int,
    contact_id: int,
) -> JoinRequest | None:
    """Close a pending request after Telegram confirms actual membership."""
    request = await session.scalar(
        select(JoinRequest)
        .where(
            JoinRequest.channel_id == channel_id,
            JoinRequest.contact_id == contact_id,
            JoinRequest.status.in_(("pending", "scheduled", "processing", "approved")),
        )
        .order_by(JoinRequest.created_at.desc(), JoinRequest.id.desc())
        .with_for_update()
    )
    if request is None:
        return None
    request.status = "joined"
    request.processed_at = datetime.now(UTC)
    request.lease_owner = None
    request.lease_expires_at = None
    request.error = ""
    return request


async def finish_join_request(
    session: AsyncSession,
    request_id: int,
    worker_id: str,
    *,
    success: bool,
    error: str = "",
) -> bool:
    result = await session.execute(
        update(JoinRequest)
        .where(
            JoinRequest.id == request_id,
            JoinRequest.status == "processing",
            JoinRequest.lease_owner == worker_id,
        )
        .values(
            status="approved" if success else "failed",
            processed_at=datetime.now(UTC),
            lease_owner=None,
            lease_expires_at=None,
            error=error[:500],
        )
    )
    await session.commit()
    return bool(cast(CursorResult[tuple[int]], result).rowcount)


async def finish_join_request_terminal(
    session: AsyncSession,
    request_id: int,
    worker_id: str,
    *,
    status: str,
    error: str,
) -> bool:
    if status not in {"joined", "failed"}:
        raise ValueError("unsupported terminal join request status")
    result = await session.execute(
        update(JoinRequest)
        .where(
            JoinRequest.id == request_id,
            JoinRequest.status == "processing",
            JoinRequest.lease_owner == worker_id,
        )
        .values(
            status=status,
            processed_at=datetime.now(UTC),
            lease_owner=None,
            lease_expires_at=None,
            error=error[:500],
        )
    )
    await session.commit()
    return bool(cast(CursorResult[tuple[int]], result).rowcount)


def actionable_delivery_operation(now: datetime) -> ColumnElement[bool]:
    dependency = aliased(DeliveryOperation)
    dependency_status = (select(dependency.status)
        .where(dependency.id == DeliveryOperation.depends_on_operation_id)
        .correlate(DeliveryOperation).limit(1).scalar_subquery())
    return or_(
        and_(DeliveryOperation.status.in_(("scheduled", "retry")), DeliveryOperation.due_at <= now,
            or_(DeliveryOperation.depends_on_operation_id.is_(None), dependency_status == "sent")),
        and_(DeliveryOperation.status == "processing", DeliveryOperation.lease_expires_at < now),
    )


async def queue_snapshot(session: AsyncSession, *, include_owner: bool = True) -> dict[str, tuple[int, int, float]]:
    now = datetime.now(UTC)
    pending_count, pending_oldest = (
        await session.execute(
            select(
                func.coalesce(func.sum(InboxSource.pending_count), 0),
                func.min(InboxSource.next_available_at),
            ).where(InboxSource.source_key != "view", InboxSource.pending_count > 0,
                    true() if include_owner else InboxSource.bot_id.is_not(None))
        )
    ).one()
    processing_count, processing_oldest = (
        await session.execute(
            select(func.count(InboxEvent.id), func.min(InboxEvent.available_at)).where(
                InboxEvent.source_key != "view",
                InboxEvent.status == QueueStatus.PROCESSING.value,
                true() if include_owner else InboxEvent.bot_id.is_not(None),
            )
        )
    ).one()
    event_oldest = min(
        (value for value in (pending_oldest, processing_oldest) if value is not None),
        default=None,
    )
    event_dead = 0  # Terminal history is sampled separately, never on the ingestion path.
    event_age = max(0.0, (now - event_oldest).total_seconds()) if event_oldest is not None else 0.0
    result: dict[str, tuple[int, int, float]] = {
        "events": (int(pending_count) + int(processing_count), event_dead, event_age)
    }
    queries: dict[str, Select[Any]] = {
        "deliveries": select(func.count(GreetingDelivery.id), func.min(GreetingDelivery.due_at)).where(
            GreetingDelivery.status.in_(("scheduled", "retry", "processing"))
        ),
        "approvals": select(func.count(JoinRequest.id), func.min(JoinRequest.due_at)).where(
            JoinRequest.status.in_(("scheduled", "processing"))
        ),
        "join_activations": select(
            func.count(JoinRequestActivation.id), func.min(JoinRequestActivation.due_at)
        ).where(JoinRequestActivation.status.in_(("pending", "processing"))),
        "content_operations": select(
            func.count(), func.min(case(
                (DeliveryOperation.status == "processing", DeliveryOperation.lease_expires_at),
                else_=DeliveryOperation.due_at,
            ))
        ).where(actionable_delivery_operation(now)),
        "rotation": select(
            func.count(RotationRecommendation.id), func.min(RotationRecommendation.due_at)
        ).where(RotationRecommendation.status.in_(("scheduled", "retry", "processing"))),
        "owner_notifications": select(
            func.count(OwnerNotification.id), func.min(OwnerNotification.due_at)
        ).where(OwnerNotification.status.in_(("pending", "retry", "processing"))),
    }
    for queue, query in queries.items():
        count, oldest = (await session.execute(query)).one()
        age = max(0.0, (now - oldest).total_seconds()) if oldest is not None else 0.0
        dead = 0
        result[queue] = (int(count), dead, age)
    return result
