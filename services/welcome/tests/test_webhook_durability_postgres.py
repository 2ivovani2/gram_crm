from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome.models import Base, InboxEvent, InboxSource
from gramly_welcome.repository import insert_inbox_event

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="PostgreSQL test database required")


async def test_duplicate_writes_wal_without_replaying_or_growing_queue() -> None:
    assert DATABASE_URL
    schema = "webhook_durability_" + uuid.uuid4().hex
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            assert await insert_inbox_event(session, source_key="interface", update_id=7,
                                           payload={"update_id": 7}, bot_id=None)
        # Simulate a fully processed event. A replay must not re-activate it.
        async with sessions() as session, session.begin():
            await session.execute(update(InboxEvent).values(status="completed"))
            await session.execute(update(InboxSource).values(pending_count=0, next_available_at=None))
            previous_xmin = await session.scalar(text("SELECT xmin::text FROM inbox_source"))
        for _ in range(2):
            async with sessions() as session, session.begin():
                assert not await insert_inbox_event(session, source_key="interface", update_id=7,
                    payload={"update_id": 7, "changed": True}, bot_id=None)
                current_xmin = await session.scalar(text("SELECT xmin::text FROM inbox_source"))
                assert current_xmin != previous_xmin  # A new row version requires WAL.
                previous_xmin = current_xmin
                source = await session.scalar(select(InboxSource))
                event = await session.scalar(select(InboxEvent))
                assert source and source.pending_count == 0 and source.next_available_at is None
                assert event and event.status == "completed" and event.payload == {"update_id": 7}
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
