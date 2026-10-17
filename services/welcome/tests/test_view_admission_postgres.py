from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import view_bot
from gramly_welcome.models import Base, Owner, ViewUserState

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="PostgreSQL required")


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[async_sessionmaker[Any]]:
    assert DATABASE_URL
    schema = "view_admission_" + uuid.uuid4().hex
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(view_bot, "session_factory", sessions)
    monkeypatch.setattr(view_bot, "view_capacity_available", AsyncMock(return_value=True))
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add(Owner(id=1, telegram_id=1))
        yield sessions
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def test_concurrent_requests_share_one_cooldown_and_one_update_reuses_admission(
    store: async_sessionmaker[Any],
) -> None:
    assert sum(await asyncio.gather(*(view_bot._reserve_analysis(1) for _ in range(8)))) == 1
    async with store() as session, session.begin():
        await session.execute(update(ViewUserState).values(last_analysis_at=datetime.now(UTC) - timedelta(seconds=11)))
    token = view_bot._analysis_reservations.set(set())
    try:
        assert await view_bot._reserve_analysis(1)
        assert await view_bot._reserve_analysis(1)  # Public/private items in one bounded batch.
    finally:
        view_bot._analysis_reservations.reset(token)
    assert not await view_bot._reserve_analysis(1)  # A fresh update cannot reuse the admission.


@pytest.mark.parametrize("target", ["@durov", "https://t.me/+invite"])
async def test_private_forward_and_collection_cannot_bypass_cooldown(
    store: async_sessionmaker[Any], monkeypatch: pytest.MonkeyPatch, target: str,
) -> None:
    async with store() as session, session.begin():
        session.add(ViewUserState(owner_id=1, pending_action="collection_add:1", last_analysis_at=datetime.now(UTC)))
    bot = AsyncMock()
    connect = AsyncMock()
    monkeypatch.setattr(view_bot, "view_bot", lambda: bot)
    monkeypatch.setattr(view_bot, "connect_private", connect)
    monkeypatch.setattr(view_bot, "_send", AsyncMock())
    assert not await view_bot._analyze_private(1, 1, -1001)
    assert await view_bot._handle_collection_text(1, 1, target)
    bot.get_chat.assert_not_awaited()
    connect.assert_not_awaited()
