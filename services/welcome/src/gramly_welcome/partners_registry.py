"""Indexed, read-only onboarding check; never used in Hello's delivery path."""
import asyncio
import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .config import Settings, get_settings
from .db import session_dependency
from .models import ManagedBot

router = APIRouter()


@router.get("/internal/partners/bots/{telegram_id}")
async def registered_bot(
    telegram_id: int,
    session: Annotated[AsyncSession, Depends(session_dependency)],
    settings: Annotated[Settings, Depends(get_settings)],
    supplied: Annotated[str, Header(alias="X-Gramly-Registry-Secret")] = "",
) -> dict[str, bool]:
    secret = settings.partners_registry_secret
    if len(secret) < 32 or not supplied.isascii() or not hmac.compare_digest(secret, supplied):
        raise HTTPException(403, "Нет доступа")
    if not 0 < telegram_id < 2**63:
        raise HTTPException(400, "Некорректный идентификатор")
    async with asyncio.timeout(2.5):
        await session.execute(text("SET LOCAL statement_timeout='2s'"))
        found = await session.scalar(select(exists().where(ManagedBot.telegram_id == telegram_id)))
    return {"registered": bool(found)}
