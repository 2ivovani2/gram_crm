"""Authenticated scenario configuration, using the shared chain editor."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .app_api import CsrfUserDep, CurrentUserDep, SessionDep, _owned_bot_or_404
from .config import get_settings
from .content_service import ContentValidationError, DraftConflictError
from .delays import MAX_DELAY_SECONDS
from .idempotency import IdempotencyConflictError, claim_request, store_response
from .models import Channel, ContentFlow, FlowScenario
from .scenario_service import (
    create_scenario,
    owned_scenario,
    require_enabled,
    scenario_document,
    update_scenario,
)

router = APIRouter(prefix="/api/v1", tags=["scenarios"])
Trigger = Literal["idle", "join_request", "joined", "text"]


class ScenarioCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    trigger: Trigger
    channel_id: int | None = None
    idle_seconds: int = Field(default=3600, ge=60, le=MAX_DELAY_SECONDS)
    repeat: bool = True
    continue_after_subscription: bool = False


class ScenarioUpdate(BaseModel):
    expected_revision: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=128)
    trigger: Trigger | None = None
    channel_id: int | None = None
    idle_seconds: int | None = Field(default=None, ge=60, le=MAX_DELAY_SECONDS)
    repeat: bool | None = None
    continue_after_subscription: bool | None = None
    enabled: bool | None = None


def failure(exc: Exception) -> HTTPException:
    if isinstance(exc, LookupError):
        return HTTPException(404, str(exc))
    if isinstance(exc, IntegrityError):
        return HTTPException(409, "Для этого события и канала уже есть сценарий")
    return HTTPException(
        409 if isinstance(exc, (DraftConflictError, IdempotencyConflictError)) else 422, str(exc)
    )


@router.get("/scenario-capabilities")
async def capabilities(user: CurrentUserDep) -> dict[str, bool]:
    return {"enabled": get_settings().flow_scenarios_enabled}


@router.get("/bots/{bot_id}/scenarios")
async def list_scenarios(bot_id: int, user: CurrentUserDep, session: SessionDep) -> dict[str, Any]:
    await _owned_bot_or_404(session, user.auth.owner.id, bot_id)
    if not get_settings().flow_scenarios_enabled:
        return {"enabled": False, "scenarios": [], "channels": []}
    items = await session.scalars(
        select(FlowScenario)
        .join(ContentFlow)
        .where(FlowScenario.bot_id == bot_id, ContentFlow.is_active.is_(True))
        .order_by(FlowScenario.id)
    )
    channels = await session.scalars(
        select(Channel)
        .where(Channel.bot_id == bot_id, Channel.is_active.is_(True), Channel.connection_enabled.is_(True))
        .order_by(Channel.title)
    )
    return {
        "enabled": True,
        "scenarios": [await scenario_document(session, item) for item in items],
        "channels": [{"id": c.id, "title": c.title} for c in channels],
    }


@router.post("/bots/{bot_id}/scenarios", status_code=201)
async def add_scenario(
    bot_id: int,
    payload: ScenarioCreate,
    user: CsrfUserDep,
    session: SessionDep,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
) -> dict[str, Any]:
    try:
        stored = await claim_request(
            session,
            owner_id=user.auth.owner.id,
            key=idempotency_key,
            payload={"action": "scenario.create", "bot_id": bot_id, **payload.model_dump()},
        )
        if stored is not None:
            return stored.body
        item = await create_scenario(
            session,
            owner_id=user.auth.owner.id,
            bot_id=bot_id,
            author_id=user.auth.owner.telegram_id,
            **payload.model_dump(),
        )
        body = await scenario_document(session, item)
        await store_response(session, owner_id=user.auth.owner.id, key=idempotency_key, status=201, body=body)
        return body
    except (LookupError, ContentValidationError, IdempotencyConflictError, IntegrityError) as exc:
        await session.rollback()
        raise failure(exc) from exc


@router.patch("/scenarios/{scenario_id}")
async def change_scenario(
    scenario_id: int,
    payload: ScenarioUpdate,
    user: CsrfUserDep,
    session: SessionDep,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
) -> dict[str, Any]:
    try:
        values = payload.model_dump(exclude_unset=True)
        expected = values.pop("expected_revision")
        if any(value is None for key, value in values.items() if key != "channel_id"):
            raise ContentValidationError("Настройка не может быть пустой")
        stored = await claim_request(
            session,
            owner_id=user.auth.owner.id,
            key=idempotency_key,
            payload={
                "action": "scenario.update",
                "id": scenario_id,
                **payload.model_dump(exclude_unset=True),
            },
        )
        if stored is not None:
            return stored.body
        item = await update_scenario(session, user.auth.owner.id, scenario_id, expected, values)
        body = await scenario_document(session, item)
        await store_response(session, owner_id=user.auth.owner.id, key=idempotency_key, status=200, body=body)
        return body
    except (LookupError, ContentValidationError, IdempotencyConflictError, IntegrityError) as exc:
        await session.rollback()
        raise failure(exc) from exc


@router.delete("/scenarios/{scenario_id}")
async def remove_scenario(
    scenario_id: int,
    payload: ScenarioUpdate,
    user: CsrfUserDep,
    session: SessionDep,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
) -> dict[str, Any]:
    try:
        require_enabled()
        stored = await claim_request(
            session,
            owner_id=user.auth.owner.id,
            key=idempotency_key,
            payload={"action": "scenario.remove", "id": scenario_id, "revision": payload.expected_revision},
        )
        if stored is not None:
            return stored.body
        item = await owned_scenario(session, user.auth.owner.id, scenario_id, lock=True)
        if item.revision != payload.expected_revision:
            raise DraftConflictError("Сценарий изменён. Обновите данные перед удалением")
        item.enabled = False
        item.revision += 1
        flow = await session.get(ContentFlow, item.flow_id)
        assert flow is not None
        flow.is_active = False
        # Remove the trigger slot; versions stay archived for delivery/history retention.
        await session.delete(item)
        body = {"removed": True}
        await store_response(session, owner_id=user.auth.owner.id, key=idempotency_key, status=200, body=body)
        return body
    except (LookupError, ContentValidationError, IdempotencyConflictError) as exc:
        await session.rollback()
        raise failure(exc) from exc
