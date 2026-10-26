from __future__ import annotations

import uuid
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import func, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from .broadcasts import verify_broadcast_media
from .commercial import BotLimitError, lock_bot_admission
from .media_quota import OWNER_USAGE_SQL
from .models import (
    AdImpression,
    Broadcast,
    Channel,
    DeliveryJob,
    DepartureEvent,
    EditorMedia,
    EventLog,
    ManagedBot,
    Owner,
    OwnerNotification,
    RotationChannel,
    WelcomeDraft,
)


class BotTransferError(RuntimeError):
    pass


@dataclass(frozen=True)
class BotTransferResult:
    bot_id: int
    source_owner_id: int
    target_owner_id: int
    moved: dict[str, int]


TRANSFERRED_OWNER_MODELS = (
    WelcomeDraft,
    Broadcast,
    DepartureEvent,
    RotationChannel,
    AdImpression,
    EventLog,
    DeliveryJob,
)


async def transfer_bot(
    session: AsyncSession,
    *,
    bot_id: int,
    target_owner_id: int,
    admin_username: str,
    reason: str,
    now: datetime | None = None,
) -> BotTransferResult:
    """Move one bot and its bot-scoped product data in the caller's transaction."""
    current = now or datetime.now(UTC)
    source_owner_id = await session.scalar(select(ManagedBot.owner_id).where(ManagedBot.id == bot_id))
    if source_owner_id is None:
        raise BotTransferError("Bot not found")
    if source_owner_id == target_owner_id:
        raise BotTransferError("Bot already belongs to this owner")

    owners = list(
        (
            await session.scalars(
                select(Owner)
                .where(Owner.id.in_((source_owner_id, target_owner_id)))
                .order_by(Owner.id)
                .with_for_update(key_share=True)
            )
        ).all()
    )
    # Native owner actions already hold Owner before touching a bot. Use that
    # order here too; web content holds Bot before Flow/Version through commit.
    bot = await session.scalar(select(ManagedBot).where(ManagedBot.id == bot_id)
        .with_for_update(key_share=True).execution_options(populate_existing=True))
    if bot is None:
        raise BotTransferError("Bot not found")
    if bot.owner_id != source_owner_id:
        raise BotTransferError("Bot ownership changed; retry the transfer")
    from .setup_access import assert_content_edit_allowed
    try:
        await assert_content_edit_allowed(session, bot_id)
    except ValueError as exc:
        raise BotTransferError(str(exc)) from exc
    if bot.deletion_requested_at is not None:
        raise BotTransferError("Bot deletion is in progress")
    owner_by_id = {owner.id: owner for owner in owners}
    source_owner = owner_by_id.get(bot.owner_id)
    target_owner = owner_by_id.get(target_owner_id)
    if source_owner is None or target_owner is None:
        raise BotTransferError("Source or target owner not found")

    try:
        access = await lock_bot_admission(session, target_owner_id, now=current)
    except BotLimitError as exc:
        raise BotTransferError("Target owner has reached the bot limit") from exc

    for owner_id in sorted((bot.owner_id, target_owner_id)):
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended("
                                   "'welcome-media-quota:' || CAST(CAST(:owner AS bigint) AS text), 0))"), {"owner": owner_id})
    source_owner_id = bot.owner_id
    # Assets can be shared with the source owner's other bots. Copy DB authority
    # for this bot's broadcasts rather than moving that shared authority globally.
    copied_media: dict[str, str] = {}
    for broadcast in await session.scalars(select(Broadcast).where(Broadcast.bot_id == bot.id).with_for_update()):
        content = await verify_broadcast_media(session, source_owner_id, broadcast.content, allow_legacy=True)
        for item in content["attachments"]:
            original_id = item["media_id"]
            if original_id not in copied_media:
                clone_id = uuid.uuid4()
                session.add(EditorMedia(id=clone_id, owner_id=target_owner_id,
                                        descriptor={k: deepcopy(v) for k, v in item.items() if k != "media_id"}))
                copied_media[original_id] = str(clone_id)
            item["media_id"] = copied_media[original_id]
        broadcast.content = content
    await session.flush()
    moved: dict[str, int] = {}
    for model in TRANSFERRED_OWNER_MODELS:
        statement = update(model).where(model.bot_id == bot.id, model.owner_id == source_owner_id)
        if model is DeliveryJob:
            # Terminal queue copies keep provenance and their retention timestamp.
            statement = statement.where(DeliveryJob.status.in_(("pending", "signaled", "processing", "retry")))
        result = await session.execute(statement.values(owner_id=target_owner_id))
        moved[model.__tablename__] = int(cast(CursorResult[Any], result).rowcount or 0)

    bot.owner_id = target_owner_id
    bot.updated_at = current
    await session.flush()
    used = int(await session.scalar(text(OWNER_USAGE_SQL), {"owner": target_owner_id}) or 0)
    reserved = int(await session.scalar(select(func.coalesce(func.sum(EditorMedia.reserved_bytes), 0)).where(
        EditorMedia.owner_id == target_owner_id, EditorMedia.upload_status == "uploading",
    )) or 0)
    if used + reserved > access.media_storage_bytes:
        raise BotTransferError("Target owner has reached the media storage limit")
    bot_label = f"@{bot.username}" if bot.username else bot.display_name
    existing_issues = bot.delivery_issues or {}
    issue_channel_ids = [
        issue.get("channel_id") for key, issue in existing_issues.items()
        if key.startswith("external_approval:") and isinstance(issue.get("channel_id"), int)
    ]
    channel_names: dict[int, str] = {row[0]: row[1] for row in (await session.execute(
        select(Channel.id, Channel.title).where(Channel.bot_id == bot.id, Channel.id.in_(issue_channel_ids))
    )).all()} if issue_channel_ids else {}
    affected = [
        str(channel_names.get(issue.get("channel_id")) or issue.get("channel_title")
            or f"канал #{issue.get('channel_id') or '?'}")
        for key, issue in existing_issues.items() if key.startswith("external_approval:")
    ]
    issue_note = (
        "\n\nВнимание: в каналах " + ", ".join(affected[:5])
        + (f" и ещё {len(affected) - 5}" if len(affected) > 5 else "")
        + " уже были одобрения заявок другими ботами. Проверьте их права и автоприём."
        if affected else ""
    )
    if "invalid_bot_token" in existing_issues:
        issue_note += "\n\nТокен бота требует обновления."
    transfer_id = uuid.uuid4().hex
    session.add_all(
        [
            OwnerNotification(
                owner_id=source_owner_id,
                kind="bot_transfer",
                dedupe_key=f"bot-transfer:{transfer_id}:source",
                sequence=0,
                payload={
                    "title": "Бот передан",
                    "body": f"{bot_label} передан другому владельцу. Причина: {reason}",
                },
                status="pending",
                due_at=current,
            ),
            OwnerNotification(
                owner_id=target_owner_id,
                kind="bot_transfer",
                dedupe_key=f"bot-transfer:{transfer_id}:target",
                sequence=0,
                payload={
                    "title": "Бот добавлен",
                    "body": f"{bot_label} передан вам. Каналы, приветствия и база уже доступны.{issue_note}",
                },
                status="pending",
                due_at=current,
            ),
            EventLog(
                bot_id=bot.id,
                owner_id=target_owner_id,
                event_type="welcome_admin_mutation",
                level="security",
                message="bot_transferred",
                context={
                    "admin": admin_username,
                    "bot_id": bot.id,
                    "source_owner_id": source_owner_id,
                    "target_owner_id": target_owner_id,
                    "reason": reason,
                    "moved": moved,
                },
            ),
        ]
    )
    await session.flush()
    return BotTransferResult(bot.id, source_owner_id, target_owner_id, moved)
