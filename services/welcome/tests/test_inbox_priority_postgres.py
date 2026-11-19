from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from gramly_welcome.inbox_policy import CLIENT_URGENT_SQL, client_actor_id
from gramly_welcome.models import Base, Channel, InboxEvent, ManagedBot, Owner
from gramly_welcome.processor import _upsert_channel
from gramly_welcome.repository import (
    _inbox_claim_query,
    claim_inbox_batch,
    finish_inbox_events,
    insert_inbox_event,
)


def member(actor: int) -> dict[str, Any]:
    return {"chat_member": {"from": {"id": 999}, "new_chat_member": {"user": {"id": actor}}}}


def join(actor: int) -> dict[str, Any]:
    return {"chat_join_request": {"from": {"id": actor}}}


def test_membership_actor_is_subscriber_not_approving_owner() -> None:
    assert client_actor_id(member(101)) == 101
    assert client_actor_id(join(102)) == 102
    assert client_actor_id({"callback_query": {"from": {"id": 103}}}) == 103
    assert client_actor_id({"message": {"from": {"id": True}}}) is None
    assert client_actor_id({"message": {"from": {"id": "123"}}}) is None


@pytest.fixture
async def db() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    url = os.getenv("WELCOME_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Isolated PostgreSQL required")
    schema = "inbox_priority_" + uuid.uuid4().hex
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as c:
        await c.execute(text(f'CREATE SCHEMA "{schema}"'))
        await c.run_sync(Base.metadata.create_all)
    async with sessions() as s, s.begin():
        s.add(Owner(id=1, telegram_id=1))
        await s.flush()
        s.add(
            ManagedBot(
                id=1,
                owner_id=1,
                telegram_id=11,
                public_id=uuid.uuid4(),
                display_name="isolated",
                token_ciphertext="test",
                webhook_secret="test",
                path_secret="test",
            )
        )
        await s.flush()
        s.add(
            Channel(
                id=1,
                bot_id=1,
                telegram_id=-1,
                title="Channel",
                username="",
                connection_enabled=True,
                is_active=True,
            )
        )
    try:
        yield sessions
    finally:
        async with engine.begin() as c:
            await c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()


async def add(sessions: async_sessionmaker[AsyncSession], events: list[tuple[int, dict[str, Any]]]) -> None:
    async with sessions() as s, s.begin():
        for update_id, payload in events:
            await insert_inbox_event(s, source_key="bot:test", update_id=update_id, payload=payload, bot_id=1)


async def claim(sessions: async_sessionmaker[AsyncSession], limit: int = 4, priority: bool = True) -> list[InboxEvent]:
    async with sessions() as s:
        return await claim_inbox_batch(
            s,
            worker_id="test",
            limit=limit,
            lease_seconds=180,
            include_owner=False,
            prioritize_clients=priority,
        )


async def test_join_skips_membership_backlog_and_keeps_fifo_progress(db: async_sessionmaker[AsyncSession]) -> None:
    await add(db, [(i, member(100 + i)) for i in range(1, 21)] + [(21, join(900)), (22, join(901))])
    rows = await claim(db)
    assert [r.update_id for r in rows[:2]] == [21, 22]
    assert len(rows) == 4 and any(r.update_id < 21 for r in rows)


async def test_priority_cannot_overtake_same_actor_but_other_actor_is_free(db: async_sessionmaker[AsyncSession]) -> None:
    await add(db, [(1, member(101)), (2, join(101)), (3, join(102))])
    rows = await claim(db, 2)
    assert {r.update_id for r in rows} == {1, 3}
    async with db() as s, s.begin():
        await finish_inbox_events(s, [r.id for r in rows if r.update_id == 1], "test")
    following = await claim(db, 2)
    assert [r.update_id for r in following] == [2]


async def test_retry_and_processing_fence_actor_and_webhook_duplicate_keeps_identity(db: async_sessionmaker[AsyncSession]) -> None:
    await add(db, [(1, member(101)), (2, join(101)), (3, join(102))])
    async with db() as s, s.begin():
        await s.execute(
            update(InboxEvent)
            .where(InboxEvent.update_id == 1)
            .values(status="retry", available_at=datetime.now(UTC) + timedelta(minutes=1))
        )
        assert not await insert_inbox_event(
            s, source_key="bot:test", update_id=1, payload=join(999), bot_id=1
        )
    rows = await claim(db, 4)
    assert [r.update_id for r in rows] == [3]
    async with db() as s:
        original = await s.scalar(select(InboxEvent).where(InboxEvent.update_id == 1))
        assert original is not None and original.actor_id == 101


async def test_single_slot_fifo_turn_prevents_membership_starvation(db: async_sessionmaker[AsyncSession]) -> None:
    await add(db, [(1, member(101))] + [(i, join(100 + i)) for i in range(2, 9)])
    seen = []
    for turn in range(4):
        rows = await claim(db, 1, turn % 4 != 3)
        assert len(rows) == 1
        seen.append(rows[0].update_id)
        async with db() as s, s.begin():
            await finish_inbox_events(s, [rows[0].id], "test")
    assert seen[:3] == [2, 3, 4] and seen[3] == 1


async def test_channel_readers_are_concurrent_and_configuration_writer_is_fenced(db: async_sessionmaker[AsyncSession]) -> None:
    async with db() as first, first.begin():
        assert await _upsert_channel(first, 1, {"id": -1, "title": "Channel"}) == 1
        async with db() as second, second.begin():
            assert (
                await asyncio.wait_for(_upsert_channel(second, 1, {"id": -1, "title": "Channel"}), 0.5) == 1
            )

        async def disable() -> None:
            async with db() as writer, writer.begin():
                await writer.execute(text("SET LOCAL lock_timeout='150ms'"))
                await writer.execute(update(Channel).where(Channel.id == 1).values(is_active=False))

        with pytest.raises(DBAPIError):
            await disable()


async def test_simultaneous_metadata_updates_do_not_upgrade_shared_locks(db: async_sessionmaker[AsyncSession]) -> None:
    async with db() as first, first.begin():
        assert await _upsert_channel(first, 1, {"id": -1, "title": "Renamed"}) == 1

        async def rename() -> int | None:
            async with db() as second, second.begin():
                return await _upsert_channel(second, 1, {"id": -1, "title": "Renamed"})

        task = asyncio.create_task(rename())
        await asyncio.sleep(0.02)
        assert not task.done()
    assert await asyncio.wait_for(task, 1) == 1


async def test_urgent_selection_uses_partial_index(db: async_sessionmaker[AsyncSession]) -> None:
    await add(db, [(i, member(100+i)) for i in range(1, 101)] + [(101, join(999))])
    async with db() as session, session.begin():
        await session.execute(text("ANALYZE inbox_event"))
        await session.execute(text("SET LOCAL enable_seqscan=off"))
        query = _inbox_claim_query(datetime.now(UTC), "bot:test").where(
            InboxEvent.bot_id.is_not(None), text(CLIENT_URGENT_SQL),
        ).limit(10)
        sql = str(query.compile(dialect=session.get_bind().dialect, compile_kwargs={"literal_binds": True}))
        plan = "\n".join((await session.execute(text("EXPLAIN " + sql))).scalars())
        assert "ix_inbox_client_priority" in plan
