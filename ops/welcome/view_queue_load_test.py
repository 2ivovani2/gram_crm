"""Isolated PostgreSQL queue regression; external View work is simulated.

Never sends Telegram requests. Uses a temporary schema only on test/staging DBs.
Checks slot refill, actor ordering, lease recovery, timeout retry and Hello isolation.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta

from gramly_welcome.models import Base, InboxEvent, InboxSource, ManagedBot, Owner
from gramly_welcome.repository import claim_inbox_batch, finish_inbox_event
from gramly_welcome.workers import events, leased, view
from gramly_welcome.workers.health import WorkerHealth
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def run() -> None:
    url = os.environ.get("WELCOME_TEST_DATABASE_URL") or os.environ["WELCOME_DATABASE_URL"]
    database = make_url(url).database or ""
    if not database.endswith(("_test", "_staging")):
        raise ValueError("Queue benchmark is permitted only on test/staging databases")
    schema = "view_queue_test_" + uuid.uuid4().hex
    engine = create_async_engine(url, pool_size=4, max_overflow=0,
                                 connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    stopping = asyncio.Event()
    release_slow = asyncio.Event()
    fast_done = asyncio.Event()
    tasks: list[asyncio.Task[None]] = []
    fast_count = 0
    active_actors: set[int | None] = set()
    ordered: dict[int | None, list[int]] = {}
    delays: list[float] = []
    started = time.monotonic()

    async def fake_analysis(event: InboxEvent, worker_id: str, _attempts: int) -> None:
        nonlocal fast_count
        assert event.actor_id not in active_actors, "Concurrent actions for one actor"
        active_actors.add(event.actor_id)
        try:
            if event.update_id == 5 and event.attempts == 1:
                raise TimeoutError("Simulated analysis timeout")
            if event.update_id == 0:
                await release_slow.wait()
            await asyncio.sleep(0.02)
            async with sessions() as session, session.begin():
                assert await finish_inbox_event(session, event.id, worker_id)
            ordered.setdefault(event.actor_id, []).append(event.update_id)
            if event.actor_id != 0:
                delays.append(time.monotonic() - started)
                fast_count += 1
                if fast_count == 196:
                    fast_done.set()
        finally:
            active_actors.remove(event.actor_id)

    async def capacity() -> bool:
        return True  # Slot benchmark; admission/failure recovery is covered separately.

    async def hello() -> None:
        while True:
            async with sessions() as session:
                batch = await claim_inbox_batch(session, worker_id="hello:test", limit=32,
                                               lease_seconds=180, include_owner=False)
            if not batch:
                return
            assert all(event.bot_id is not None for event in batch)
            await events.process_claimed_batch(batch, "hello:test", 3, 16)

    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        now = datetime.now(UTC)
        async with sessions() as session, session.begin():
            owner = Owner(telegram_id=-1)
            session.add(owner)
            await session.flush()
            bot = ManagedBot(owner_id=owner.id, public_id=uuid.uuid4(), telegram_id=-2, display_name="Load test",
                             token_ciphertext="unused", webhook_secret="unused", path_secret="unused")
            session.add(bot)
            await session.flush()
            session.add_all([InboxSource(source_key="view", pending_count=199, next_available_at=now),
                             InboxSource(source_key="bot:test", bot_id=bot.id, pending_count=1000,
                                         next_available_at=now)])
            for i in range(200):
                session.add(InboxEvent(source_key="view", update_id=i, actor_id=i // 4,
                                       payload={}, available_at=now,
                                       status="processing" if i == 8 else "pending",
                                       lease_owner="crashed:test" if i == 8 else None,
                                       lease_expires_at=now - timedelta(seconds=1) if i == 8 else None))
            session.add_all([InboxEvent(source_key="bot:test", bot_id=bot.id, update_id=i,
                                       payload={"poll": {}}, available_at=now) for i in range(1000)])
        view.view_capacity_available = capacity
        view.session_factory = sessions  # type: ignore[assignment]
        events.session_factory = sessions  # type: ignore[assignment]
        leased.session_factory = sessions  # type: ignore[assignment]
        view.process_claimed_event = fake_analysis
        started = time.monotonic()
        tasks = [asyncio.create_task(view.consume_view_queue("view:test", 3, stopping, 0.01,
                                                            WorkerHealth({"view": 90}))),
                 asyncio.create_task(view.consume_view_queue("view:peer", 3, stopping, 0.01,
                                                            WorkerHealth({"view": 90}))),
                 asyncio.create_task(hello())]
        await asyncio.wait_for(fast_done.wait(), 90)
        assert not release_slow.is_set()
        fast_seconds = time.monotonic() - started
        release_slow.set()
        async with asyncio.timeout(10):
            while True:
                async with sessions() as session:
                    remaining = await session.scalar(select(func.count(InboxEvent.id)).where(
                        InboxEvent.status != "completed"))
                if remaining == 0:
                    break
                await asyncio.sleep(0.02)
        stopping.set()
        await asyncio.gather(*tasks)
        assert all(ids == sorted(ids) for ids in ordered.values())
        async with sessions() as session:
            attempts = await session.scalar(select(InboxEvent.attempts).where(
                InboxEvent.source_key == "view", InboxEvent.update_id == 5))
            pending = await session.scalar(select(func.sum(InboxSource.pending_count)))
        assert attempts == 2 and pending == 0
        print(json.dumps({"hello_acknowledged": 1000, "view_completed": 200,
                          "fast_view_finished_before_slow": True, "fast_view_seconds": round(fast_seconds, 3),
                          "queue_p95_seconds": round(sorted(delays)[185], 3),
                          "lost": 0, "actor_order": "preserved", "timeout_attempts": attempts,
                          "expired_lease_recovered": True, "external_work": "simulated"}))
    finally:
        stopping.set()
        release_slow.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
