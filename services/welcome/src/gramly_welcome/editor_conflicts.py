"""Explicit conflict resolution keeps pre-existing owner drafts recoverable."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from .app_api import CsrfUserDep, CurrentUserDep, SessionDep
from .content_service import DraftConflictError, lock_content_bot, open_draft
from .editor_api import editor_document
from .idempotency import claim_request, store_response
from .models import ContentFlowVersion
from .setup_api import Key, failure, unit
from .setup_requests import snapshot

router = APIRouter(prefix="/api/v1/editor", tags=["chain-editor"])


class ResolveConflict(BaseModel):
    expected_revision: int = Field(ge=1)
    published_id: int
    choice: Literal["keep_draft", "use_published"]


@router.get("/flows/{flow_id}/conflict")
async def comparison(flow_id: int, user: CurrentUserDep, session: SessionDep) -> dict[str, Any]:
    try:
        await lock_content_bot(session, user.auth.owner.id, flow_id=flow_id)
        draft = await session.scalar(
            select(ContentFlowVersion).where(
                ContentFlowVersion.flow_id == flow_id, ContentFlowVersion.status == "draft"
            )
        )
        if draft is None:
            raise LookupError("Черновик не найден")
        return {
            "current": await snapshot(session, flow_id),
            "draft": await snapshot(session, flow_id, "draft"),
            "revision": draft.edit_revision,
            "conflict": draft.publish_conflict,
        }
    except (ValueError, LookupError) as exc:
        raise failure(exc) from exc


@router.post("/flows/{flow_id}/conflict")
async def resolve(
    flow_id: int, payload: ResolveConflict, user: CsrfUserDep, session: SessionDep, idempotency_key: Key
) -> dict[str, Any]:
    try:
        async with unit(session):
            await lock_content_bot(session, user.auth.owner.id, flow_id=flow_id)
            stored = await claim_request(
                session,
                owner_id=user.auth.owner.id,
                key=idempotency_key,
                payload={"action": "editor.resolve_conflict", "flow": flow_id, **payload.model_dump()},
            )
            if stored:
                return stored.body
            draft = await session.scalar(
                select(ContentFlowVersion)
                .where(ContentFlowVersion.flow_id == flow_id, ContentFlowVersion.status == "draft")
                .with_for_update()
            )
            published_id = await session.scalar(
                select(ContentFlowVersion.id).where(
                    ContentFlowVersion.flow_id == flow_id, ContentFlowVersion.status == "published"
                )
            )
            if (
                draft is None
                or not draft.publish_conflict
                or draft.edit_revision != payload.expected_revision
                or published_id != payload.published_id
            ):
                raise DraftConflictError("Сравнение устарело. Загрузите актуальные версии")
            if payload.choice == "keep_draft":
                draft.publish_conflict = False
                draft.edit_revision += 1
            else:
                draft.status = "archived"
                await session.flush()
                await open_draft(session, user.auth.owner.id, flow_id, user.auth.owner.telegram_id)
            body = await editor_document(flow_id, user.auth.owner.id, user.auth.owner.telegram_id, session)
            await store_response(
                session, owner_id=user.auth.owner.id, key=idempotency_key, status=200, body=body
            )
        return body
    except (ValueError, LookupError, HTTPException) as exc:
        raise failure(exc) from exc
