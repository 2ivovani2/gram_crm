"""Authenticated setup requests, restricted editor and atomic owner decisions."""

from __future__ import annotations

import hashlib
import uuid
from contextlib import asynccontextmanager
from typing import Annotated, Any

from aiogram import Bot
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import or_, select, true
from sqlalchemy.exc import IntegrityError

from . import setup_requests as service
from .app_api import CsrfUserDep, CurrentUserDep, SessionDep, SettingsDep
from .config import get_settings
from .content_service import ContentValidationError, DraftConflictError
from .db import owner_transaction
from .editor_api import SaveDraft, editor_document, save_editor_document
from .editor_assets import stream_asset, upload_editor_media
from .idempotency import IdempotencyConflictError, claim_request, store_response
from .models import (
    Channel,
    ContentAttachment,
    ContentFlow,
    ContentFlowVersion,
    ContentSetupBot,
    ContentSetupEvent,
    ContentSetupFlow,
    ContentSetupMedia,
    ContentSetupRequest,
    Owner,
)
from .scenario_api import ScenarioCreate
from .setup_access import OPEN_SETUP_STATUSES, content_setup_scope, setup_scope

router = APIRouter(prefix="/api/v1/setup", tags=["content-setup"])
Key = Annotated[str, Header(alias="Idempotency-Key")]


class CreateRequest(BaseModel):
    bot_ids: list[int] = Field(min_length=1, max_length=100)
    username: str = Field(min_length=1, max_length=33)
    note: str = Field(default="", max_length=2000)


class Decision(BaseModel):
    expected_revision: int = Field(ge=1)
    comment: str = Field(default="", max_length=2000)
    review_hash: str = Field(default="", max_length=64)


class Claim(BaseModel):
    token: str = Field(min_length=40, max_length=64)


class ProposedScenario(ScenarioCreate):
    enabled: bool = False


class ChangeFlow(BaseModel):
    expected_package_revision: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=128)
    removed: bool = False
    scenario: dict[str, Any] | None = None


@asynccontextmanager
async def unit(session: Any) -> Any:
    shared = owner_transaction.get() is session
    token = owner_transaction.set(session)
    try:
        yield
        await session.flush()
    except BaseException:
        owner_transaction.reset(token)
        if not shared:
            await session.rollback()
        raise
    else:
        owner_transaction.reset(token)
        await session.commit()


def enabled() -> None:
    if not get_settings().content_setup_enabled:
        raise HTTPException(503, "Настройка приветок пока недоступна")


def failure(exc: Exception) -> HTTPException:
    if isinstance(exc, HTTPException):
        return exc
    code = (
        404
        if isinstance(exc, LookupError)
        else 403
        if isinstance(exc, PermissionError)
        else 409
        if isinstance(exc, (DraftConflictError, IdempotencyConflictError, IntegrityError))
        else 422
    )
    return HTTPException(
        code,
        "Заявка или цепочка конфликтует с существующей. Обновите данные"
        if isinstance(exc, IntegrityError)
        else str(exc),
    )


async def document(
    session: Any, item: ContentSetupRequest, actor: Owner, *, detail: bool = True
) -> dict[str, Any]:
    request_owner = await session.get(Owner, item.owner_id) if detail else None
    owner_label = (
        (
            "@" + request_owner.username
            if request_owner.username
            else request_owner.first_name or "Владелец ботов"
        )
        if request_owner
        else ""
    )
    rows = await service.mappings(session, item) if detail else []
    selected_bots = list(
        await session.scalars(select(ContentSetupBot).where(ContentSetupBot.request_id == item.id))
    )
    choices = []
    if detail and item.status in OPEN_SETUP_STATUSES:
        for bot in selected_bots:
            channels = await session.scalars(
                select(Channel).where(
                    Channel.bot_id == bot.bot_id,
                    Channel.is_active.is_(True),
                    Channel.connection_enabled.is_(True),
                )
            )
            choices.append(
                {
                    "id": bot.bot_id,
                    "name": bot.bot_name,
                    "channels": [{"id": c.id, "title": c.title} for c in channels],
                }
            )
    bot_ids = {
        b.id: b.bot_id
        for b in await session.scalars(select(ContentSetupBot).where(ContentSetupBot.request_id == item.id))
    }
    events = (
        list(
            await session.scalars(
                select(ContentSetupEvent)
                .where(ContentSetupEvent.request_id == item.id)
                .order_by(ContentSetupEvent.id.desc())
                .limit(100)
            )
        )
        if detail
        else []
    )
    return {
        "id": item.id,
        "owner_label": owner_label,
        "role": "owner" if actor.id == item.owner_id else "delegate",
        "bots": choices,
        "bot_names": [b.bot_name for b in selected_bots],
        "status": item.status,
        "status_label": service.STATUSES[item.status],
        "revision": item.status_revision,
        "package_revision": item.package_revision,
        "invite_claimed": item.delegate_telegram_id is not None,
        "delegate_username": item.delegate_username,
        "note": item.note,
        "invite_expires_at": item.invite_expires_at.isoformat(),
        "payload_purged": item.payload_purged_at is not None,
        "flows": [
            {
                "id": row.id,
                "flow_id": row.editor_flow_id,
                "bot_id": bot_ids[row.request_bot_id],
                "name": row.name,
                "kind": row.kind,
                "removed": row.removed,
                "scenario": row.proposed_settings,
            }
            for row in rows
        ],
        "history": [
            {
                "id": event.id,
                "kind": event.kind,
                "comment": event.comment,
                "created_at": event.created_at.isoformat(),
                "author": "owner" if event.actor_id == item.owner_id else "delegate",
                "context": event.context,
            }
            for event in reversed(events)
        ],
    }


@router.get("/requests")
async def list_requests(
    user: CurrentUserDep, session: SessionDep, before: int | None = None
) -> dict[str, Any]:
    rows = list(
        await session.scalars(
            select(ContentSetupRequest)
            .where(
                or_(
                    ContentSetupRequest.owner_id == user.auth.owner.id,
                    (ContentSetupRequest.delegate_owner_id == user.auth.owner.id)
                    & (ContentSetupRequest.delegate_telegram_id == user.auth.owner.telegram_id),
                ),
                ContentSetupRequest.id < before if before is not None else true(),
            )
            .order_by(ContentSetupRequest.id.desc())
            .limit(50)
        )
    )
    return {
        "enabled": get_settings().content_setup_enabled,
        "requests": [await document(session, item, user.auth.owner, detail=False) for item in rows],
        "has_more": len(rows) == 50,
    }


@router.post("/requests", status_code=201)
async def create(
    payload: CreateRequest, user: CsrfUserDep, session: SessionDep, idempotency_key: Key
) -> dict[str, Any]:
    enabled()
    try:
        async with unit(session):
            stored = await claim_request(
                session,
                owner_id=user.auth.owner.id,
                key=idempotency_key,
                payload={"action": "setup.create", **payload.model_dump()},
            )
            if stored:
                return stored.body
            item, token = await service.create_request(
                session, user.auth.owner, payload.bot_ids, payload.username, payload.note
            )
            body = await document(session, item, user.auth.owner)
            await store_response(
                session, owner_id=user.auth.owner.id, key=idempotency_key, status=201, body=body
            )
        return {**body, "invite_token": token}
    except (ValueError, LookupError, PermissionError, IntegrityError) as exc:
        raise failure(exc) from exc


@router.post("/claim")
async def claim(
    payload: Claim, user: CsrfUserDep, session: SessionDep, settings: SettingsDep, idempotency_key: Key
) -> dict[str, Any]:
    enabled()
    # Fresh server-side Telegram identity; the stored username can have changed since login.
    try:
        async with Bot(settings.interface_bot_token) as bot:
            chat = await bot.get_chat(user.auth.owner.telegram_id, request_timeout=5)
        usernames = list(chat.active_usernames or [])
        if chat.username:
            usernames.append(chat.username)
    except Exception:
        raise HTTPException(502, "Не удалось проверить ваш Telegram username. Повторите позже") from None
    try:
        async with unit(session):
            stored = await claim_request(
                session,
                owner_id=user.auth.owner.id,
                key=idempotency_key,
                payload={
                    "action": "setup.claim",
                    "token_hash": hashlib.sha256(payload.token.encode()).hexdigest(),
                },
            )
            if stored:
                item = await service.authorized(session, int(stored.body["id"]), user.auth.owner, lock=True)
                service.require_role(item, user.auth.owner, "delegate")
                return await document(session, item, user.auth.owner)
            item = await service.claim_invite(session, payload.token, user.auth.owner, usernames)
            body = await document(session, item, user.auth.owner)
            await store_response(
                session, owner_id=user.auth.owner.id, key=idempotency_key, status=200, body=body
            )
        return body
    except (ValueError, LookupError, PermissionError) as exc:
        raise failure(exc) from exc


@router.get("/requests/{request_id}")
async def details(request_id: int, user: CurrentUserDep, session: SessionDep) -> dict[str, Any]:
    try:
        return await document(
            session, await service.authorized(session, request_id, user.auth.owner), user.auth.owner
        )
    except LookupError as exc:
        raise failure(exc) from exc


@router.post("/requests/{request_id}/actions/{name}")
async def decide(
    request_id: int,
    name: str,
    payload: Decision,
    user: CsrfUserDep,
    session: SessionDep,
    idempotency_key: Key,
) -> dict[str, Any]:
    if name != "cancel":
        enabled()
    try:
        # Telegram GET preflight happens before bot locks; its live digest is checked again under locks.
        checked_live = ""
        if name == "accept":
            item = await service.authorized(session, request_id, user.auth.owner)
            service.require_role(item, user.auth.owner, "owner")
            if item.status == "awaiting_owner":
                checked_live = (await service.comparison(session, item))["live_hash"]
                await service.validate_package(session, item, rights=True)
            await session.rollback()
        async with unit(session):
            item = await service.authorized(session, request_id, user.auth.owner, lock=True)
            if name in {"review", "accept", "return", "reissue"}:
                service.require_role(item, user.auth.owner, "owner")
            elif name in {"take", "start", "submit"}:
                service.require_role(item, user.auth.owner, "delegate")
            stored = await claim_request(
                session,
                owner_id=user.auth.owner.id,
                key=idempotency_key,
                payload={"action": "setup." + name, "id": request_id, **payload.model_dump()},
            )
            if stored:
                return stored.body
            extra: dict[str, Any] = {}
            if name == "review":
                extra["comparison"] = await service.review(
                    session, item, user.auth.owner, payload.expected_revision
                )
            elif name == "accept":
                await service.accept_package(
                    session,
                    item,
                    user.auth.owner,
                    payload.expected_revision,
                    payload.review_hash,
                    checked_live_hash=checked_live,
                    comment=payload.comment,
                )
            else:
                token = await service.action(
                    session, item, user.auth.owner, name, payload.expected_revision, comment=payload.comment
                )
                if token:
                    extra["invite_token"] = token
            body = {**await document(session, item, user.auth.owner), **extra}
            persisted = {k: v for k, v in body.items() if k != "invite_token"}
            await store_response(
                session, owner_id=user.auth.owner.id, key=idempotency_key, status=200, body=persisted
            )
        return body
    except (ValueError, LookupError, PermissionError, IntegrityError) as exc:
        raise failure(exc) from exc


async def editable(
    session: Any, request_id: int, actor: Owner, flow_id: int
) -> tuple[ContentSetupRequest, ContentSetupFlow]:
    enabled()
    item = await service.authorized(session, request_id, actor, lock=True)
    service.require_role(item, actor, "delegate")
    if item.status != "in_work":
        raise ContentValidationError("Правки доступны только в статусе «В работе»")
    row = next((row for row in await service.mappings(session, item) if row.editor_flow_id == flow_id), None)
    if row is None:
        raise LookupError("Цепочка не найдена в этой заявке")
    return item, row


def restricted_document(body: dict[str, Any], request_id: int, row: ContentSetupFlow) -> dict[str, Any]:
    body = {
        "flow": dict(body["flow"]),
        "version": {
            k: v
            for k, v in body["version"].items()
            if k
            in {"id", "number", "edit_revision", "first_delay_seconds", "button_style", "publish_conflict"}
        },
        "steps": body["steps"],
        "channels": body["channels"],
    }
    body["flow"]["name"] = row.name
    body["channels"] = [{"id": c["id"], "title": c["title"]} for c in body["channels"]]
    for step in body["steps"]:
        for media in step["attachments"]:
            media["preview_url"] = f"/api/v1/setup/requests/{request_id}/media/by-key/{media['id']}"
    body["setup_request_id"] = request_id
    return body


@router.get("/requests/{request_id}/editor/{flow_id}")
async def read_editor(
    request_id: int, flow_id: int, user: CurrentUserDep, session: SessionDep
) -> dict[str, Any]:
    try:
        async with unit(session):
            item, row = await editable(session, request_id, user.auth.owner, flow_id)
            token = content_setup_scope.set(
                await setup_scope(
                    session,
                    item,
                    actor_owner_id=user.auth.owner.id,
                    actor_telegram_id=user.auth.owner.telegram_id,
                    role="edit",
                )
            )
            try:
                body = await editor_document(flow_id, item.owner_id, user.auth.owner.telegram_id, session)
            finally:
                content_setup_scope.reset(token)
        return restricted_document(body, request_id, row)
    except (ValueError, LookupError, PermissionError) as exc:
        raise failure(exc) from exc


@router.put("/requests/{request_id}/drafts/{version_id}")
async def save_editor(
    request_id: int,
    version_id: int,
    payload: SaveDraft,
    user: CsrfUserDep,
    session: SessionDep,
    idempotency_key: Key,
) -> dict[str, Any]:
    try:
        async with unit(session):
            flow_id = await session.scalar(
                select(ContentFlowVersion.flow_id).where(ContentFlowVersion.id == version_id)
            )
            if flow_id is None:
                raise LookupError("Черновик не найден")
            item, row = await editable(session, request_id, user.auth.owner, flow_id)
            token = content_setup_scope.set(
                await setup_scope(
                    session,
                    item,
                    actor_owner_id=user.auth.owner.id,
                    actor_telegram_id=user.auth.owner.telegram_id,
                    role="edit",
                )
            )
            try:
                body = await save_editor_document(
                    version_id,
                    payload,
                    owner_id=item.owner_id,
                    actor_owner_id=user.auth.owner.id,
                    actor_telegram_id=user.auth.owner.telegram_id,
                    session=session,
                    idempotency_key=idempotency_key,
                )
                # Editor idempotency replays must not advance the package revision a second time.
                key = "saved:" + idempotency_key
                existing = await session.scalar(
                    select(ContentSetupEvent.id).where(
                        ContentSetupEvent.request_id == item.id, ContentSetupEvent.event_key == key
                    )
                )
                if existing is None:
                    item.package_revision += 1
                    row.removed = False
                    await service.log_event(
                        session,
                        item,
                        user.auth.owner,
                        "saved",
                        key=key,
                        context={"flow": row.id, "revision": item.package_revision},
                    )
            finally:
                content_setup_scope.reset(token)
        return restricted_document(body, request_id, row)
    except (ValueError, LookupError, PermissionError, IntegrityError) as exc:
        raise failure(exc) from exc


@router.patch("/requests/{request_id}/flows/{flow_id}")
async def change_flow(
    request_id: int,
    flow_id: int,
    payload: ChangeFlow,
    user: CsrfUserDep,
    session: SessionDep,
    idempotency_key: Key,
) -> dict[str, Any]:
    from .scenario_service import validate_channel

    try:
        async with unit(session):
            item, row = await editable(session, request_id, user.auth.owner, flow_id)
            stored = await claim_request(
                session,
                owner_id=user.auth.owner.id,
                key=idempotency_key,
                payload={
                    "action": "setup.flow",
                    "request": request_id,
                    "flow": flow_id,
                    **payload.model_dump(),
                },
            )
            if stored:
                return stored.body
            if item.package_revision != payload.expected_package_revision:
                raise DraftConflictError("Пакет изменён. Обновите заявку")
            if row.kind == "scenario" and payload.scenario is not None:
                if set(payload.scenario) - set(service.SCENARIO_FIELDS):
                    raise ContentValidationError("Неизвестные настройки сценария")
                values = ProposedScenario(name=payload.name, **payload.scenario).model_dump(exclude={"name"})
                clone = await session.get(ContentFlow, flow_id)
                assert clone is not None
                if not payload.removed:
                    await validate_channel(session, clone.bot_id, values["trigger"], values["channel_id"])
                row.proposed_settings = values
            elif payload.scenario is not None:
                raise ContentValidationError("Настройки триггера доступны только сценариям")
            row.name, row.removed = payload.name.strip(), payload.removed
            if not row.name:
                raise ContentValidationError("Укажите название цепочки")
            item.package_revision += 1
            await service.log_event(
                session,
                item,
                user.auth.owner,
                "flow_changed",
                context={"flow": row.id, "revision": item.package_revision},
            )
            body = await document(session, item, user.auth.owner)
            await store_response(
                session, owner_id=user.auth.owner.id, key=idempotency_key, status=200, body=body
            )
        return body
    except (ValueError, LookupError, PermissionError, IntegrityError) as exc:
        raise failure(exc) from exc


@router.post("/requests/{request_id}/media", status_code=201)
async def upload(
    request_id: int, request: Request, user: CsrfUserDep, session: SessionDep, settings: SettingsDep
) -> dict[str, Any]:
    try:
        item = await service.authorized(session, request_id, user.auth.owner)
        service.require_role(item, user.auth.owner, "delegate")
        if item.status != "in_work":
            raise ContentValidationError("Заявка не в работе")
        enabled()
        owner_id = item.owner_id
        asset = await upload_editor_media(request, owner_id=owner_id, session=session, settings=settings)
        async with unit(session):
            item = await service.authorized(session, request_id, user.auth.owner, lock=True)
            service.require_role(item, user.auth.owner, "delegate")
            if item.status != "in_work":
                raise ContentValidationError("Доступ отозван во время загрузки")
            await service.preserve_media(
                session,
                item.id,
                {k: v for k, v in asset.items() if k not in {"media_id", "preview_url"}},
                uuid.UUID(asset["media_id"]),
            )
        return {**asset, "preview_url": f"/api/v1/setup/requests/{request_id}/media/{asset['media_id']}"}
    except (ValueError, LookupError, PermissionError) as exc:
        raise failure(exc) from exc


@router.get("/requests/{request_id}/media/{media_id}")
async def media(
    request_id: int, media_id: uuid.UUID, user: CurrentUserDep, session: SessionDep, settings: SettingsDep
) -> Any:
    try:
        item = await service.authorized(session, request_id, user.auth.owner)
        if item.payload_purged_at is not None or item.status not in OPEN_SETUP_STATUSES:
            raise LookupError("Доступ к редактору закрыт")
        asset = await session.scalar(
            select(ContentSetupMedia).where(
                ContentSetupMedia.request_id == item.id, ContentSetupMedia.editor_media_id == media_id
            )
        )
        if asset is None:
            raise LookupError("Файл не найден")
        return await stream_asset(asset.descriptor, settings, session=session)
    except (ValueError, LookupError, PermissionError) as exc:
        raise failure(exc) from exc


@router.get("/requests/{request_id}/media/by-key/{attachment_id}")
async def attachment(
    request_id: int, attachment_id: int, user: CurrentUserDep, session: SessionDep, settings: SettingsDep
) -> Any:
    try:
        item = await service.authorized(session, request_id, user.auth.owner)
        if item.status not in OPEN_SETUP_STATUSES:
            raise LookupError("Доступ к редактору закрыт")
        asset = await session.scalar(
            select(ContentSetupMedia)
            .join(ContentAttachment, ContentAttachment.storage_key == ContentSetupMedia.storage_key)
            .where(ContentSetupMedia.request_id == item.id, ContentAttachment.id == attachment_id)
        )
        if asset is None:
            raise LookupError("Файл не найден")
        return await stream_asset(asset.descriptor, settings, session=session)
    except (ValueError, LookupError, PermissionError) as exc:
        raise failure(exc) from exc


@router.post("/requests/{request_id}/bots/{bot_id}/scenarios", status_code=201)
async def add_scenario(
    request_id: int,
    bot_id: int,
    payload: ScenarioCreate,
    user: CsrfUserDep,
    session: SessionDep,
    idempotency_key: Key,
) -> dict[str, Any]:
    enabled()
    try:
        async with unit(session):
            item = await service.authorized(session, request_id, user.auth.owner, lock=True)
            service.require_role(item, user.auth.owner, "delegate")
            if item.status != "in_work":
                raise ContentValidationError("Заявка не в работе")
            stored = await claim_request(
                session,
                owner_id=user.auth.owner.id,
                key=idempotency_key,
                payload={
                    "action": "setup.scenario",
                    "request": request_id,
                    "bot": bot_id,
                    **payload.model_dump(),
                },
            )
            if stored:
                return stored.body
            await service.add_scenario_proposal(
                session, item, user.auth.owner, bot_id, {**payload.model_dump(), "enabled": False}
            )
            body = await document(session, item, user.auth.owner)
            await store_response(
                session, owner_id=user.auth.owner.id, key=idempotency_key, status=201, body=body
            )
        return body
    except (ValueError, LookupError, PermissionError, IntegrityError) as exc:
        raise failure(exc) from exc


@router.get("/requests/{request_id}/comparison")
async def read_comparison(request_id: int, user: CurrentUserDep, session: SessionDep) -> dict[str, Any]:
    try:
        item = await service.authorized(session, request_id, user.auth.owner)
        return await service.comparison(session, item)
    except LookupError as exc:
        raise failure(exc) from exc


@router.get("/requests/{request_id}/history")
async def history(request_id: int, user: CurrentUserDep, session: SessionDep, before: int) -> dict[str, Any]:
    try:
        item = await service.authorized(session, request_id, user.auth.owner)
        rows = list(
            await session.scalars(
                select(ContentSetupEvent)
                .where(ContentSetupEvent.request_id == item.id, ContentSetupEvent.id < before)
                .order_by(ContentSetupEvent.id.desc())
                .limit(50)
            )
        )
        return {
            "events": [
                {
                    "id": e.id,
                    "kind": e.kind,
                    "comment": e.comment,
                    "created_at": e.created_at.isoformat(),
                    "author": "owner" if e.actor_id == item.owner_id else "delegate",
                    "context": e.context,
                }
                for e in reversed(rows)
            ],
            "has_more": len(rows) == 50,
        }
    except LookupError as exc:
        raise failure(exc) from exc
