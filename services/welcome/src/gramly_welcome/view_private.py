"""Private broadcast channels entered through an explicit invite link."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from sqlalchemy import select
from telethon import functions, types, utils
from telethon.errors import (
    ChannelPrivateError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    InviteRequestSentError,
)

from . import view_analysis
from .config import get_settings
from .crypto import TokenKeyring
from .db import session_factory
from .models import EventLog, ViewChannelSnapshot, ViewMtprotoAccount, ViewPrivateChannel, ViewUserState
from .view_collector import collect_one
from .view_pool import PrivateBindingUnavailable, ViewPoolError, healthy_account_conditions, lease_account

INVITE_PATTERN = re.compile(
    r"(?<![\w/])(?:https?://)?(?:t\.me|telegram\.me)/(?:joinchat/|\+)([A-Za-z0-9_-]{8,128})(?![\w-])",
    re.I,
)


def parse_invites(text: str) -> list[str]:
    return list(dict.fromkeys(match.group(1) for match in INVITE_PATTERN.finditer(text)))


class PrivateChannelError(ValueError):
    pass


class JoinApprovalRequired(PrivateChannelError):
    code = "join_approval_required"


async def _import_channel(client: Any, invite_hash: str) -> object | None:
    try:
        result = await client(functions.messages.ImportChatInviteRequest(hash=invite_hash))
    except InviteRequestSentError as exc:
        raise JoinApprovalRequired("Для этой ссылки требуется одобрение администратора") from exc
    return _joined_channel(result)


async def _link_event(owner_id: int, event: str, fingerprint: str) -> bool:
    """Product receipts contain no invitation, submitted text or Telegram payload."""
    from sqlalchemy.dialects.postgresql import insert

    try:
        async with session_factory() as session, session.begin():
            await session.execute(insert(ViewUserState).values(owner_id=owner_id).on_conflict_do_nothing())
            state = await session.get(ViewUserState, owner_id, with_for_update=True)
            if state is None:
                return False
            now = datetime.now(UTC)
            waiting = state.private_link_waiting_since
            current = view_analysis.observation.get()
            context: dict[str, Any] = {"target_key": fingerprint}
            if current:
                context["update_id"] = current.update_id
                if await session.scalar(select(EventLog.id).where(
                    EventLog.owner_id == owner_id, EventLog.event_type == event,
                    EventLog.context["update_id"].astext == str(current.update_id),
                    EventLog.context["target_key"].astext == fingerprint,
                ).limit(1)):
                    return waiting is not None
            if event == "private_link_join_approval_required" and waiting is None:
                state.private_link_waiting_since = now
            if event == "private_link_analysis_started":
                context["replacement"] = waiting is not None
                if waiting:
                    context["replacement_wait_seconds"] = max(0, (now - waiting).total_seconds())
            if event == "private_link_analysis_completed":
                context["replacement"] = waiting is not None
                state.private_link_waiting_since = None
            session.add(EventLog(owner_id=owner_id, event_type=event,
                                 message=event, context=context))
            return waiting is not None
    except Exception as exc:
        logging.getLogger(__name__).warning("Private link event failed event=%s class=%s", event, type(exc).__name__)
        return False


def _joined_channel(result: object) -> object | None:
    # Telethon 1.45 wraps Updates in ChatInviteJoinResultOk.
    updates = getattr(result, "updates", result)
    return next((chat for chat in getattr(updates, "chats", ()) if getattr(chat, "broadcast", False)), None)


async def connect_private(owner_id: int, invite_hash: str, *, expected_channel_id: int | None = None) -> tuple[int, str, int | None, datetime]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", invite_hash):
        raise PrivateChannelError("Ссылка-приглашение не распознана")
    fingerprint = sha256(invite_hash.encode("ascii")).hexdigest()
    if await _link_event(owner_id, "private_link_received", fingerprint):
        await _link_event(owner_id, "private_link_replacement_received", fingerprint)
    async with session_factory() as session:
        assigned = await session.scalar(select(ViewPrivateChannel.account_id).join(
            ViewMtprotoAccount, ViewMtprotoAccount.id == ViewPrivateChannel.account_id,
        ).where(
            ViewPrivateChannel.invite_fingerprint == fingerprint,
            ViewPrivateChannel.status == "active",
            *healthy_account_conditions(datetime.now(UTC)),
        ).limit(1))
    try:
        async with lease_account(assigned, for_private_join=assigned is None) as (account_id, client):
            invite = await client(functions.messages.CheckChatInviteRequest(hash=invite_hash))
            if isinstance(invite, types.ChatInviteAlready):
                channel = invite.chat
            else:
                if isinstance(invite, types.ChatInvitePeek):
                    is_broadcast = bool(getattr(invite.chat, "broadcast", False))
                    requires_approval = False
                    paid = False
                elif isinstance(invite, types.ChatInvite):
                    is_broadcast = bool(invite.channel and invite.broadcast)
                    requires_approval = bool(invite.request_needed)
                    paid = getattr(invite, "subscription_pricing", None) is not None
                else:
                    is_broadcast, requires_approval, paid = False, False, False
                if not is_broadcast:
                    raise PrivateChannelError("Ссылка ведёт не на канал")
                if paid:
                    raise PrivateChannelError("Платное приглашение не поддерживается. Пришлите обычную ссылку")
                if requires_approval:
                    raise JoinApprovalRequired("Для этой ссылки требуется одобрение администратора")
                channel = await _import_channel(client, invite_hash)
            if channel is None or not getattr(channel, "broadcast", False):
                raise PrivateChannelError("Ссылка ведёт не на канал")
            channel_id = utils.get_peer_id(channel)
            if expected_channel_id is not None and channel_id != expected_channel_id:
                raise PrivateChannelError("Приглашение больше не подтверждает доступ к этому каналу")
            full = await client(functions.channels.GetFullChannelRequest(channel=channel))
            raw_members = getattr(full.full_chat, "participants_count", None)
            members = int(raw_members) if raw_members is not None else None
            title = str(getattr(channel, "title", "Закрытый канал"))[:255]
            await _link_event(owner_id, "private_link_analysis_started", fingerprint)
            await collect_one(client, channel, channel_id)
            observed = datetime.now(UTC)
            async with session_factory() as session, session.begin():
                existing = await session.scalar(
                    select(ViewPrivateChannel).where(
                        ViewPrivateChannel.owner_id == owner_id,
                        ViewPrivateChannel.channel_id == channel_id,
                    ).with_for_update()
                )
                if expected_channel_id is not None and (existing is None or existing.status != "active"
                        or existing.invite_fingerprint != fingerprint):
                    raise PrivateChannelError("Сохранённый доступ изменился. Отправьте новое приглашение")
                if existing is None:
                    session.add(ViewPrivateChannel(
                        owner_id=owner_id,
                        channel_id=channel_id,
                        account_id=account_id,
                        invite_ciphertext=TokenKeyring.parse(get_settings().token_encryption_keys).encrypt(invite_hash),
                        invite_fingerprint=fingerprint,
                        title=title,
                        status="active",
                    ))
                else:
                    existing.account_id = account_id
                    existing.status = "active"
                    existing.title = title
                    existing.invite_fingerprint = fingerprint
                    existing.invite_ciphertext = TokenKeyring.parse(get_settings().token_encryption_keys).encrypt(invite_hash)
                session.add(ViewChannelSnapshot(
                    channel_id=channel_id,
                    username="",
                    title=title,
                    subscriber_count=members,
                    observed_at=observed,
                ))
            await _link_event(owner_id, "private_link_analysis_completed", fingerprint)
            return channel_id, title, members, observed
    except JoinApprovalRequired:
        await _link_event(owner_id, "private_link_join_approval_required", fingerprint)
        raise
    except (InviteHashExpiredError, InviteHashInvalidError) as exc:
        raise PrivateChannelError("Ссылка истекла или отозвана. Отправьте новое приглашение") from exc
    except ViewPoolError as exc:
        raise PrivateChannelError(str(exc)) from exc


async def analyze_saved_private(owner_id: int, channel_id: int) -> tuple[str, int | None, datetime]:
    async with session_factory() as session:
        linked = await session.scalar(select(ViewPrivateChannel).where(
            ViewPrivateChannel.owner_id == owner_id, ViewPrivateChannel.channel_id == channel_id,
            ViewPrivateChannel.status == "active"))
    if linked is None:
        raise PrivateChannelError("Нет сохранённого доступа к этому каналу")
    account_id = None
    try:
        async with lease_account(private_channel_id=channel_id) as (account_id, client):
            entity = await client.get_entity(channel_id)
            if not getattr(entity, "broadcast", False) or utils.get_peer_id(entity) != channel_id:
                raise PrivateChannelError("Нет доступа к каналу")
            full = await client(functions.channels.GetFullChannelRequest(channel=entity))
            raw_count = getattr(full.full_chat, "participants_count", None)
            count = int(raw_count) if raw_count is not None else None
            title = str(getattr(entity, "title", "Закрытый канал"))[:255]
            await collect_one(client, entity, channel_id)
            observed = datetime.now(UTC)
            async with session_factory() as session, session.begin():
                permitted = await session.scalar(select(ViewPrivateChannel.id).where(
                    ViewPrivateChannel.owner_id == owner_id, ViewPrivateChannel.channel_id == channel_id,
                    ViewPrivateChannel.status == "active"))
                if permitted is None:
                    raise PrivateChannelError("Сохранённый доступ изменился. Отправьте новое приглашение")
                session.add(ViewChannelSnapshot(
                    channel_id=channel_id, username="", title=title,
                    subscriber_count=count, observed_at=observed,
                ))
            return title, count, observed
    except PrivateBindingUnavailable:
        # Reconnect only this owner's requested channel; the background collector never joins.
        try:
            invite_hash = TokenKeyring.parse(get_settings().token_encryption_keys).decrypt(linked.invite_ciphertext)
            if (not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", invite_hash)
                    or sha256(invite_hash.encode("ascii")).hexdigest() != linked.invite_fingerprint):
                raise ValueError("invalid_stored_invite")
        except ValueError:
            raise PrivateChannelError("Нужно новое приглашение для восстановления доступа") from None
        restored_id, title, count, observed = await connect_private(owner_id, invite_hash, expected_channel_id=channel_id)
        if restored_id != channel_id:
            raise PrivateChannelError("Приглашение больше не подтверждает доступ к этому каналу") from None
        return title, count, observed
    except ViewPoolError as exc:
        raise PrivateChannelError(str(exc)) from exc
    except ChannelPrivateError as exc:
        async with session_factory() as session, session.begin():
            for row in (await session.scalars(select(ViewPrivateChannel).where(
                ViewPrivateChannel.account_id == account_id,
                ViewPrivateChannel.channel_id == channel_id,
            ))).all():
                row.status = "lost_access"
        raise PrivateChannelError("Аккаунт потерял доступ к каналу") from exc
