"""Channel-scoped approval policy shared by both owner interfaces and workers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .commercial import feature_flag_enabled
from .delays import MAX_DELAY_SECONDS
from .join_request_policy import JOIN_REQUEST_WINDOW_SECONDS
from .models import Channel, EventLog, JoinRequest, JoinRequestActivation, ManagedBot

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
    now = datetime.now(UTC)
    channel.auto_approve = auto_approve
    channel.approval_delay_seconds = approval_delay_seconds
    channel.approval_revision += 1
    changed = 0
    if not auto_approve:
        rows = await session.execute(
            update(JoinRequest)
            .where(
                JoinRequest.channel_id == channel_id,
                JoinRequest.status.in_(("scheduled", "processing")),
            )
            .values(status="pending", due_at=None, lease_owner=None, lease_expires_at=None, error="")
            .returning(JoinRequest.id)
        )
        changed = len(rows.all())
    elif include_pending:
        origin = func.coalesce(
            JoinRequest.message_window_expires_at - timedelta(seconds=300), JoinRequest.created_at
        )
        not_before = origin + timedelta(seconds=approval_delay_seconds)
        awaiting_activation = (
            select(JoinRequestActivation.id)
            .where(
                JoinRequestActivation.join_request_id == JoinRequest.id,
                JoinRequestActivation.granted_at.is_(None),
            )
            .exists()
        )
        due = case(
            (
                awaiting_activation,
                func.greatest(now, not_before, JoinRequest.message_window_expires_at - timedelta(seconds=5)),
            ),
            else_=func.greatest(now, not_before),
        )
        rows = await session.execute(
            update(JoinRequest)
            .where(
                JoinRequest.channel_id == channel_id,
                JoinRequest.status == "pending",
            )
            .values(
                status="scheduled",
                delay_snapshot_seconds=approval_delay_seconds,
                approval_not_before_at=not_before,
                due_at=due,
                lease_owner=None,
                lease_expires_at=None,
                error="",
            )
            .returning(JoinRequest.id)
        )
        changed = len(rows.all())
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
