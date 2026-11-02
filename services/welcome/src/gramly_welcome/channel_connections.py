"""Explicit owner permission is independent of Telegram membership notifications."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Channel, EventLog, ManagedBot
from .rotation import sync_rotation_channel


def connection_rights(chat: dict[str, Any], member: dict[str, Any]) -> bool:
    return chat.get("type") == "channel" and (
        member.get("status") == "creator" or
        (member.get("status") == "administrator" and bool(member.get("can_invite_users")))
    )


async def connect_channels(
    session: AsyncSession, *, owner_id: int, bot_id: int, chats: list[dict[str, Any]],
) -> None:
    bot = await session.scalar(select(ManagedBot).where(
        ManagedBot.id == bot_id, ManagedBot.owner_id == owner_id, ManagedBot.is_active.is_(True),
    ).with_for_update(key_share=True))
    if bot is None:
        raise LookupError("Нет доступа к боту")
    for chat in chats:
        if chat.get("type") != "channel":
            raise ValueError("Выберите канал")
        channel = await session.scalar(select(Channel).where(
            Channel.bot_id == bot.id, Channel.telegram_id == int(chat["id"]),
        ).with_for_update())
        if channel is None:
            channel = Channel(bot_id=bot.id, telegram_id=int(chat["id"]))
            session.add(channel)
        channel.title = str(chat.get("title") or chat["id"])
        channel.username = str(chat.get("username") or "")
        channel.connection_enabled = True
        channel.is_active = True
        channel.can_invite_users = True
        channel.disconnected_at = None
        await session.flush()
        await sync_rotation_channel(session, bot=bot, channel_id=channel.id, active=True)
        session.add(EventLog(bot_id=bot.id, owner_id=owner_id, event_type="channel_connected",
                             level="info", message="Owner confirmed channel connection",
                             context={"chat_id": channel.telegram_id, "explicit": True}))


async def disconnect_channel(session: AsyncSession, *, owner_id: int, channel_id: int) -> None:
    channel = await session.scalar(select(Channel).join(ManagedBot).where(
        Channel.id == channel_id, ManagedBot.owner_id == owner_id,
    ).with_for_update(key_share=True))
    if channel is None:
        raise LookupError("Нет доступа к каналу")
    bot = await session.get(ManagedBot, channel.bot_id)
    assert bot is not None
    channel.connection_enabled = False
    channel.is_active = False
    channel.disconnected_at = datetime.now(UTC)
    await sync_rotation_channel(session, bot=bot, channel_id=channel.id, active=False)
    session.add(EventLog(bot_id=bot.id, owner_id=owner_id, event_type="channel_disconnected",
                         level="info", message="Owner disconnected channel",
                         context={"chat_id": channel.telegram_id, "explicit": True}))
