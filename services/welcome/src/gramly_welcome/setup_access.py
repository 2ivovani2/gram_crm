"""Explicit content capabilities; authentication and the acting owner stay unchanged."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .content_service import ContentSetupLocked
from .models import (
    ContentFlow,
    ContentFlowVersion,
    ContentSetupBot,
    ContentSetupFlow,
    ContentSetupMedia,
    ContentSetupRequest,
    ContentStep,
    EditorMedia,
    ManagedBot,
    Owner,
)

OPEN_SETUP_STATUSES = ("sent", "accepted", "in_work", "awaiting_owner")


@dataclass(frozen=True)
class SetupScope:
    request_id: int
    actor_owner_id: int
    actor_telegram_id: int
    role: Literal["edit", "publish"]
    bot_ids: frozenset[int]
    editor_flow_ids: frozenset[int]
    target_flow_ids: frozenset[int]


content_setup_scope: ContextVar[SetupScope | None] = ContextVar("content_setup_scope", default=None)


async def setup_scope(
    session: AsyncSession,
    request: ContentSetupRequest,
    *,
    actor_owner_id: int,
    actor_telegram_id: int,
    role: Literal["edit", "publish"],
) -> SetupScope:
    # The caller holds the request lock until its complete editor unit of work commits.
    rows = (
        await session.execute(
            select(ContentSetupBot.bot_id, ContentSetupFlow.editor_flow_id, ContentSetupFlow.target_flow_id)
            .join(ContentSetupFlow, ContentSetupFlow.request_bot_id == ContentSetupBot.id)
            .join(ManagedBot, ManagedBot.id == ContentSetupBot.bot_id)
            .where(
                ContentSetupBot.request_id == request.id,
                ManagedBot.owner_id == request.owner_id,
                ManagedBot.is_active.is_(True),
            )
        )
    ).all()
    return SetupScope(
        request.id,
        actor_owner_id,
        actor_telegram_id,
        role,
        frozenset(row[0] for row in rows if row[0] is not None),
        frozenset(row[1] for row in rows if row[1] is not None),
        frozenset(row[2] for row in rows if row[2] is not None),
    )


async def assert_content_edit_allowed(
    session: AsyncSession,
    bot_id: int,
    *,
    flow_id: int | None = None,
    version_id: int | None = None,
    step_id: int | None = None,
) -> None:
    scope = content_setup_scope.get()
    isolated_request = None
    if any(value is not None for value in (flow_id, version_id, step_id)):
        query = select(ContentFlow.id, ContentFlow.setup_request_id).where(ContentFlow.bot_id == bot_id)
        if flow_id is not None:
            query = query.where(ContentFlow.id == flow_id)
        else:
            query = query.join(ContentFlowVersion, ContentFlowVersion.flow_id == ContentFlow.id)
            if version_id is not None:
                query = query.where(ContentFlowVersion.id == version_id)
            else:
                query = query.join(ContentStep, ContentStep.version_id == ContentFlowVersion.id).where(
                    ContentStep.id == step_id
                )
        row = (await session.execute(query)).one_or_none()
        if row is not None:
            flow_id, isolated_request = row
    request = await session.scalar(
        select(ContentSetupRequest)
        .join(ContentSetupBot, ContentSetupBot.request_id == ContentSetupRequest.id)
        .where(ContentSetupBot.bot_id == bot_id, ContentSetupRequest.status.in_(OPEN_SETUP_STATUSES))
        .limit(1)
    )
    if isolated_request is None and request is None:
        return
    if (
        request is not None
        and scope is not None
        and scope.request_id == request.id
        and bot_id in scope.bot_ids
    ):
        if (
            scope.role == "edit"
            and request.status == "in_work"
            and (
                request.delegate_owner_id == scope.actor_owner_id
                and request.delegate_telegram_id == scope.actor_telegram_id
            )
            and isolated_request == request.id
            and flow_id in scope.editor_flow_ids
        ):
            return
        if (
            scope.role == "publish"
            and request.status == "awaiting_owner"
            and request.owner_id == scope.actor_owner_id
            and (flow_id in scope.editor_flow_ids or flow_id in scope.target_flow_ids)
        ):
            return
    request_id = request.id if request is not None else isolated_request
    raise ContentSetupLocked(
        f"Содержимое доступно через заявку на настройку #{request_id}. Завершите или отмените её перед обычным редактированием"
    )


async def guard_legacy_content(session: AsyncSession, bot_id: int, *, owner_id: int | None = None) -> None:
    # Request creation locks Owner before Bot. Albums must keep Draft -> Bot ordering.
    actual_owner = await session.scalar(select(ManagedBot.owner_id).where(ManagedBot.id == bot_id))
    if actual_owner is None or (owner_id is not None and actual_owner != owner_id):
        raise ContentSetupLocked("Бот недоступен")
    await session.scalar(select(Owner.id).where(Owner.id == actual_owner).with_for_update(key_share=True))
    current_owner = await session.scalar(select(ManagedBot.owner_id).where(ManagedBot.id == bot_id))
    if current_owner != actual_owner:
        raise ContentSetupLocked("Владелец бота изменился. Откройте настройки заново")
    await assert_content_edit_allowed(session, bot_id)


def assert_setup_publish_allowed() -> None:
    scope = content_setup_scope.get()
    if scope is not None and scope.role != "publish":
        raise ContentSetupLocked("Настройщик сдаёт пакет владельцу; самостоятельная публикация недоступна")


async def assert_setup_media_allowed(session: AsyncSession, asset: EditorMedia) -> None:
    scope = content_setup_scope.get()
    if scope is not None and (
        scope.role != "edit"
        or not await session.scalar(
            select(ContentSetupMedia.id)
            .where(
                ContentSetupMedia.request_id == scope.request_id,
                ContentSetupMedia.editor_media_id == asset.id,
            )
            .limit(1)
        )
    ):
        raise ContentSetupLocked("Файл не принадлежит этой заявке на настройку")
