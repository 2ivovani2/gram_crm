from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import maintenance
from gramly_welcome.models import Base, InboxEvent, InboxSource, OwnerAction, OwnerReply

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="PostgreSQL test database required")


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[async_sessionmaker[Any]]:
    assert DATABASE_URL
    schema = "maintenance_" + uuid.uuid4().hex
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(maintenance, "independent_session", sessions)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        yield sessions
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def test_reconciliation_commits_scheduler_locks_before_retention(
    store: async_sessionmaker[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    async with store() as session, session.begin():
        session.add(InboxSource(source_key="interface", pending_count=99))
        session.add(InboxEvent(source_key="interface", update_id=1, payload={}, available_at=now))
    await maintenance.reconcile_inbox_sources()
    # Hold the first retention transaction open. Webhook increments must still
    # obtain the scheduler row lock and observe the committed reconciliation.
    entered, release = asyncio.Event(), asyncio.Event()
    original = maintenance._transaction

    async def blocked_retention(statement: Any) -> int:
        async with store() as session, session.begin():
            await session.execute(select(InboxEvent.id).where(InboxEvent.id == 1).with_for_update())
            entered.set()
            await release.wait()
        return await original(statement)

    monkeypatch.setattr(maintenance, "_transaction", blocked_retention)
    retention = asyncio.create_task(
        maintenance._batches(
            "inbox_event",
            delete(InboxEvent).where(
                InboxEvent.id.in_(maintenance._ids(InboxEvent.id, InboxEvent.status == "completed")),
            ),
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        async with asyncio.timeout(1), store() as session, session.begin():
            source = await session.scalar(select(InboxSource).with_for_update())
            assert source is not None and source.pending_count == 1
            source.pending_count += 1
    finally:
        release.set()
        await retention


async def test_reconciliation_lock_timeout_rolls_back_without_leaving_scheduler_locked(
    store: async_sessionmaker[Any],
) -> None:
    async with store() as session, session.begin():
        session.add(InboxSource(source_key="interface", pending_count=0))
    async with store() as blocker, blocker.begin():
        await blocker.execute(select(InboxSource.source_key).with_for_update())
        started = monotonic()
        with pytest.raises(DBAPIError):
            await maintenance.reconcile_inbox_sources()
        assert 0.9 <= monotonic() - started < 2
    # Timeout rolled back the maintenance transaction; a new writer succeeds.
    async with asyncio.timeout(1), store() as session, session.begin():
        await session.execute(update(InboxSource).values(pending_count=1))


async def test_retention_skips_locked_rows_and_obeys_batch_and_run_bounds(
    store: async_sessionmaker[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(maintenance, "RETENTION_BATCH_SIZE", 2)
    monkeypatch.setattr(maintenance, "RETENTION_BATCHES", 2)
    now = datetime.now(UTC)
    async with store() as session, session.begin():
        for index in range(1, 8):
            session.add(
                InboxEvent(
                    id=index,
                    source_key="interface",
                    update_id=index,
                    payload={},
                    status="completed",
                    received_at=now - timedelta(days=100),
                )
            )
        session.add(
            InboxEvent(
                id=8,
                source_key="interface",
                update_id=8,
                payload={},
                status="retry",
                received_at=now - timedelta(days=100),
            )
        )
    async with store() as blocker, blocker.begin():
        await blocker.execute(select(InboxEvent.id).where(InboxEvent.id == 1).with_for_update())
        await maintenance._batches(
            "inbox_event",
            delete(InboxEvent).where(
                InboxEvent.id.in_(
                    maintenance._ids(
                        InboxEvent.id,
                        InboxEvent.status == "completed",
                        InboxEvent.received_at < now - timedelta(days=30),
                    ),
                )
            ),
        )
    async with store() as session:
        assert list(await session.scalars(select(InboxEvent.id).order_by(InboxEvent.id))) == [1, 6, 7, 8]


async def test_owner_payload_and_receipt_retention_preserves_recovery_states(
    store: async_sessionmaker[Any],
) -> None:
    now = datetime.now(UTC)
    rows = [
        (1, "delivered", 8),
        (2, "blocked", 8),
        (3, "failed", 8),
        (4, "superseded", 8),
        (5, "delivered", 6),
        (6, "delivered", 181),
        (7, "pending", 181),
        (8, "retry", 181),
        (9, "sending", 181),
        (10, "uncertain", 181),
        (11, "delivered", 1),
    ]
    async with store() as session, session.begin():
        for key, _status, days in rows:
            session.add(OwnerAction(update_id=key, actor_id=key, completed_at=now - timedelta(days=days)))
        session.add(OwnerAction(update_id=12, actor_id=12, completed_at=now - timedelta(days=179)))
        session.add(OwnerAction(update_id=13, actor_id=13, completed_at=now - timedelta(days=181)))
        await session.flush()
        for key, status, days in rows:
            session.add(
                OwnerReply(
                    update_id=key,
                    actor_id=key,
                    revision=1,
                    status=status,
                    payload={"text": "private"},
                    created_at=now - timedelta(days=181 if key == 11 else days),
                    delivered_at=now - timedelta(days=days) if status == "delivered" else None,
                )
            )
    await maintenance.retain_owner_history(now)
    async with store() as session:
        replies = {reply.update_id: reply for reply in (await session.scalars(select(OwnerReply))).all()}
        assert all(replies[key].payload == {} for key in (1, 2, 3, 4))
        assert all(replies[key].payload == {"text": "private"} for key in (5, 7, 8, 9, 10, 11))
        assert 6 not in replies
        assert set(await session.scalars(select(OwnerAction.update_id))) == {
            1,
            2,
            3,
            4,
            5,
            7,
            8,
            9,
            10,
            11,
            12,
        }
        assert await session.scalar(select(func.count()).select_from(OwnerReply)) == 10
