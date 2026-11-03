"""Channel-scoped approval policy shared by both owner interfaces and workers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from .commercial import feature_flag_enabled
from .delays import MAX_DELAY_SECONDS
from .join_request_policy import JOIN_REQUEST_WINDOW_SECONDS
from .models import Channel, ChannelApprovalBatch, EventLog, JoinRequest, JoinRequestActivation, ManagedBot

APPROVAL_BATCH_SIZE = 100

FLAG = "channel_approval"


class ApprovalConflict(ValueError):
    pass


async def channel_approval_enabled(session: AsyncSession) -> bool:
    return await feature_flag_enabled(session, FLAG)


def approval_settings(bot: ManagedBot, channel: Channel, *, enabled: bool) -> tuple[bool, int]:
    source = channel if enabled else bot
    return bool(source.auto_approve), int(source.approval_delay_seconds or 0)


def approval_not_before(*, expires_at: datetime | None, created_at: datetime, delay: int) -> datetime:
    origin = expires_at - timedelta(seconds=JOIN_REQUEST_WINDOW_SECONDS) if expires_at else created_at
    return origin + timedelta(seconds=delay)


async def owned_channel(session: AsyncSession, owner_id: int, channel_id: int) -> Channel:
    channel = await session.scalar(
        select(Channel)
        .join(ManagedBot)
        .where(
            Channel.id == channel_id,
            Channel.is_active.is_(True),
            ManagedBot.owner_id == owner_id,
            ManagedBot.is_active.is_(True),
        )
    )
    if channel is None:
        raise LookupError("Канал не найден")
    return channel


async def channel_request_counts(session: AsyncSession, bot_id: int) -> dict[int, tuple[int, int]]:
    rows = await session.execute(
        select(
            JoinRequest.channel_id,
            func.count().filter(JoinRequest.status == "pending"),
            func.count().filter(JoinRequest.status.in_(("scheduled", "processing"))),
        )
        .where(JoinRequest.bot_id == bot_id, JoinRequest.status.in_(("pending", "scheduled", "processing")))
        .group_by(JoinRequest.channel_id)
    )
    return {int(row[0]): (int(row[1]), int(row[2])) for row in rows}


async def set_channel_approval(
    session: AsyncSession,
    *,
    owner_id: int,
    channel_id: int,
    auto_approve: bool,
    approval_delay_seconds: int,
    revision: int,
    include_pending: bool = False,
) -> tuple[Channel, int]:
    """Caller commits settings, queue changes and its idempotent response together."""
    if not await channel_approval_enabled(session):
        raise ValueError("Настройки по каналам пока недоступны")
    if not 0 <= approval_delay_seconds <= MAX_DELAY_SECONDS:
        raise ValueError("Допустимая задержка — от 0 до 180 дней")
    # Use the same bot-first lock order as administrative ownership transfer.
    bot = await session.scalar(
        select(ManagedBot)
        .join(Channel)
        .where(
            Channel.id == channel_id,
            Channel.is_active.is_(True),
            ManagedBot.owner_id == owner_id,
            ManagedBot.is_active.is_(True),
        )
        .with_for_update(key_share=True, of=ManagedBot)
    )
    if bot is None:
        raise LookupError("Канал не найден")
    channel = await session.scalar(
        select(Channel)
        .where(Channel.id == channel_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert channel is not None
    if channel.approval_revision != revision:
        raise ApprovalConflict("Настройки изменены в другом окне. Загрузите актуальную версию.")
    if auto_approve and not channel.can_invite_users:
        raise ValueError("Нужно право приглашать пользователей. Проверьте права бота в канале.")
    batch = await session.scalar(
        select(ChannelApprovalBatch).where(ChannelApprovalBatch.channel_id == channel_id).with_for_update()
    )
    if batch is not None:
        if auto_approve and not batch.auto_approve:
            raise ApprovalConflict("Дождитесь завершения выключения автоприёма для накопленных заявок.")
        if auto_approve and include_pending:
            raise ApprovalConflict("Накопленные заявки уже обрабатываются. Дождитесь завершения.")
    now = datetime.now(UTC)
    channel.auto_approve = auto_approve
    channel.approval_delay_seconds = approval_delay_seconds
    channel.approval_revision += 1
    changed = 0
    # Delay-only edits do not move the cutoff or reschedule an existing task.
    preserve_batch = batch is not None and batch.auto_approve == auto_approve
    if not preserve_batch and (not auto_approve or include_pending):
        # A global PK watermark is bounded/index-only and also fences this channel.
        cutoff = int(await session.scalar(select(func.max(JoinRequest.id))) or 0)
        changed, remaining = await _apply_request_batch(
            session, channel_id=channel_id, auto_approve=auto_approve,
            delay_seconds=approval_delay_seconds, cutoff_id=cutoff, now=now,
        )
        if remaining:
            if batch is None:
                batch = ChannelApprovalBatch(channel_id=channel_id)
                session.add(batch)
            batch.revision = channel.approval_revision
            batch.auto_approve = auto_approve
            batch.delay_seconds = approval_delay_seconds
            batch.cutoff_id = cutoff
            batch.requested_at = now
        elif batch is not None:
            await session.delete(batch)
    session.add(
        EventLog(
            bot_id=bot.id,
            owner_id=owner_id,
            event_type="channel_approval_updated",
            message="Channel approval settings updated",
            context={
                "channel_id": channel_id,
                "auto_approve": auto_approve,
                "delay_seconds": approval_delay_seconds,
                "include_pending": include_pending,
                "changed_requests": changed,
                "revision": channel.approval_revision,
            },
        )
    )
    await session.flush()
    return channel, changed


def _batch_conditions(
    channel_id: int, auto_approve: bool, cutoff_id: int,
) -> tuple[ColumnElement[bool], ...]:
    statuses = ("pending",) if auto_approve else ("scheduled", "processing")
    return (JoinRequest.channel_id == channel_id, JoinRequest.id <= cutoff_id,
            JoinRequest.status.in_(statuses))


async def _apply_request_batch(
    session: AsyncSession, *, channel_id: int, auto_approve: bool,
    delay_seconds: int, cutoff_id: int, now: datetime,
) -> tuple[int, bool]:
    conditions = _batch_conditions(channel_id, auto_approve, cutoff_id)
    ids = list(await session.scalars(
        select(JoinRequest.id).where(*conditions).order_by(JoinRequest.id)
        .limit(APPROVAL_BATCH_SIZE).with_for_update(skip_locked=True)
    ))
    changed = 0
    if ids:
        if auto_approve:
            origin = func.coalesce(
                JoinRequest.message_window_expires_at - timedelta(seconds=300), JoinRequest.created_at
            )
            not_before = origin + timedelta(seconds=delay_seconds)
            awaiting_activation = select(JoinRequestActivation.id).where(
                JoinRequestActivation.join_request_id == JoinRequest.id,
                JoinRequestActivation.granted_at.is_(None),
            ).exists()
            due = case((awaiting_activation,
                        func.greatest(now, not_before, JoinRequest.message_window_expires_at - timedelta(seconds=5))),
                       else_=func.greatest(now, not_before))
            values = dict(status="scheduled", delay_snapshot_seconds=delay_seconds,
                          approval_not_before_at=not_before, due_at=due,
                          lease_owner=None, lease_expires_at=None, error="")
        else:
            values = dict(status="pending", due_at=None, lease_owner=None, lease_expires_at=None, error="")
        rows = await session.execute(update(JoinRequest).where(
            *conditions, JoinRequest.id.in_(ids),
        ).values(**values).returning(JoinRequest.id))
        changed = len(rows.all())
    # A locked row must keep the durable task alive; SKIP LOCKED is not exhaustion.
    remaining = bool(await session.scalar(select(select(JoinRequest.id).where(*conditions).exists())))
    return changed, remaining


async def apply_next_channel_approval_batch(session: AsyncSession) -> bool:
    """Caller owns one independent transaction/commit; no Telegram or Redis I/O."""
    candidates = list(await session.scalars(
        select(ChannelApprovalBatch.channel_id)
        .join(Channel, Channel.id == ChannelApprovalBatch.channel_id)
        .join(ManagedBot, ManagedBot.id == Channel.bot_id)
        .where(Channel.is_active.is_(True), ManagedBot.is_active.is_(True))
        .order_by(ChannelApprovalBatch.requested_at, ChannelApprovalBatch.channel_id).limit(16)
    ))
    for channel_id in candidates:
        # Match set_channel_approval and transfers: bot -> channel -> task.
        # Taking the task first would deadlock with an owner changing settings.
        bot = await session.scalar(select(ManagedBot).join(Channel).where(
            Channel.id == channel_id,
        ).with_for_update(key_share=True, of=ManagedBot, skip_locked=True))
        if bot is None:
            continue
        channel = await session.scalar(select(Channel).where(Channel.id == channel_id)
                                       .with_for_update(skip_locked=True))
        if channel is None:
            continue
        batch = await session.scalar(select(ChannelApprovalBatch).where(
            ChannelApprovalBatch.channel_id == channel_id,
        ).with_for_update(skip_locked=True))
        if batch is None:
            continue
        if not bot.is_active or not channel.is_active:
            continue  # Pausing a bot/channel must not silently discard accepted work.
        if channel.auto_approve != batch.auto_approve:
            await session.delete(batch)
            return True
        changed, remaining = await _apply_request_batch(
            session, channel_id=channel_id, auto_approve=batch.auto_approve,
            delay_seconds=batch.delay_seconds, cutoff_id=batch.cutoff_id, now=datetime.now(UTC),
        )
        if not remaining:
            await session.delete(batch)
        if changed or not remaining:
            return True
        # All source rows may be locked. Keep this task and try another channel.
    return False
