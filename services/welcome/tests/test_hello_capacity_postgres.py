from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import hello_capacity
from gramly_welcome.models import Base, InboxEvent, InboxSource
from gramly_welcome.repository import queue_snapshot

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="PostgreSQL test database required")


@pytest.mark.asyncio
async def test_owner_pressure_uses_actual_events_not_stale_source_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    assert DATABASE_URL
    schema = "hello_pressure_" + uuid.uuid4().hex
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(hello_capacity, "independent_session", sessions)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        now = datetime.now(UTC)
        async with sessions() as session, session.begin():
            # Owner claims decrement pending_count without refreshing the hint.
            session.add(InboxSource(source_key="interface", pending_count=1,
                                    next_available_at=now - timedelta(hours=10)))
        assert not await hello_capacity.hello_is_delayed()
        async with sessions() as session:
            assert (await queue_snapshot(session, include_owner=False))["events"] == (0, 0, 0.0)
            assert (await queue_snapshot(session))["events"][0] == 1
        async with sessions() as session, session.begin():
            session.add(InboxEvent(source_key="interface", update_id=1, actor_id=11,
                                   payload={}, received_at=now - timedelta(seconds=10), available_at=now))
        assert await hello_capacity.hello_is_delayed()
        async with sessions() as session, session.begin():
            await session.execute(update(InboxEvent).values(status="completed"))
        assert not await hello_capacity.hello_is_delayed()
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
