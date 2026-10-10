from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import dashboard_snapshots
from gramly_welcome.dashboard_collect import QUERIES, period, publish, sample

pytestmark = pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")


@pytest.mark.asyncio
async def test_snapshot_sql_and_fifty_fallback_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"], pool_size=10, max_overflow=0)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    class OfflineCache:
        async def mget(self, _keys: list[str]) -> None:
            raise OSError("cache offline")

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(dashboard_snapshots, "diagnostic_redis", OfflineCache)
    try:
        now = datetime.now(UTC)
        for product in ("hello", "view"):
            for days in (7, 30, 90):
                for block in (
                    ("users", "usage", "finance", "advertising", "legacy")
                    if product == "hello"
                    else ("users", "usage")
                ):
                    async with sessions() as session, session.begin():
                        await session.execute(text("SET TRANSACTION READ ONLY"))
                        await session.execute(text("SET LOCAL statement_timeout='2s'"))
                        async with asyncio.timeout(2.5):
                            result = await sample(
                                session,
                                product,
                                block,
                                {"since": period(days, now), "until": now, "days": days, "product": product},
                            )
                        assert isinstance(result, dict)
                        if block == "usage":
                            params = {"since": period(days, now), "until": now}
                            expected = [dict(row) for row in (await session.execute(text(QUERIES[product + "_usage"]), params)).mappings()]
                            def ordered(values: list[dict[str, Any]]) -> list[dict[str, Any]]:
                                return sorted(values, key=lambda entry: (entry.get("kind", ""), entry["status"]))
                            assert ordered(result["totals"]) == ordered(expected)
        from unittest.mock import AsyncMock

        cache = AsyncMock()
        await publish(sessions, cache, "view:90:usage", {"tracking_since": now}, now)
        async with sessions() as session:
            restored = await dashboard_snapshots.read_dashboard(session, "view", 90)
        assert restored["blocks"]["usage"]["data"]["tracking_since"] == now.isoformat()  # type: ignore[index]
        statements: list[str] = []

        def record(_connection: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            statements.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", record)

        async def request() -> dict[str, object]:
            async with sessions() as session:
                return await dashboard_snapshots.read_dashboard(session, "hello", 30)

        results = await asyncio.gather(*(request() for _ in range(50)))
        assert all(row["product"] == "hello" for row in results)
        assert len(statements) == 50 and all("FROM dashboard_snapshot" in sql for sql in statements)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_product_users_are_separate_and_minsk_boundary_is_inclusive() -> None:
    from uuid import uuid4

    from sqlalchemy import delete

    from gramly_welcome.models import Owner, OwnerServiceActivity

    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime(2026, 10, 7, 22, 30, tzinfo=UTC)
    params = {"since": period(7, now), "until": now, "days": 7, "product": "hello"}
    ids: list[int] = []
    try:
        async with sessions() as session:
            before_hello = await sample(session, "hello", "users", params)
            before_view = await sample(session, "view", "users", {**params, "product": "view"})
        async with sessions() as session, session.begin():
            owners = [Owner(telegram_id=-(uuid4().int % 1_000_000_000)) for _ in range(2)]
            session.add_all(owners)
            await session.flush()
            ids = [owner.id for owner in owners]
            session.add_all(
                [
                    OwnerServiceActivity(
                        owner_id=ids[0], service="hello", first_seen_at=params["since"], last_seen_at=now
                    ),
                    OwnerServiceActivity(
                        owner_id=ids[0], service="view", first_seen_at=params["since"], last_seen_at=now
                    ),
                    OwnerServiceActivity(
                        owner_id=ids[1], service="hello", first_seen_at=params["since"], last_seen_at=now
                    ),
                ]
            )
        async with sessions() as session:
            hello = await sample(session, "hello", "users", params)
            view = await sample(session, "view", "users", {**params, "product": "view"})
        assert hello["total"] - before_hello["total"] == 2
        assert view["total"] - before_view["total"] == 1
        assert hello["new"] - before_hello["new"] == 2
        assert view["new"] - before_view["new"] == 1
        assert str(hello["series"][0]["date"]) == "2026-10-02"
    finally:
        async with sessions() as session, session.begin():
            await session.execute(delete(Owner).where(Owner.id.in_(ids)))
        await engine.dispose()


@pytest.mark.asyncio
async def test_hello_usage_live_archive_counts_stay_numeric_in_database_and_cache() -> None:
    import json
    from uuid import uuid4
    from zoneinfo import ZoneInfo

    from sqlalchemy import delete, select

    from gramly_welcome.models import (
        Channel,
        Contact,
        ContentFlow,
        ContentFlowVersion,
        DashboardSnapshot,
        DeliveryHistoryDaily,
        FlowDelivery,
        ManagedBot,
        Owner,
    )

    class Cache:
        value = ""

        async def set(self, _key: str, value: str, *, ex: int) -> None:
            assert ex == 86400
            self.value = value

    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    since = period(7, now)
    params = {"since": since, "until": now, "days": 7, "product": "hello"}
    nonce = uuid4()
    key = "test:hello:numeric:" + nonce.hex
    owner_id = bot_id = 0
    try:
        async with sessions() as session:
            before = await sample(session, "hello", "usage", params)
        async with sessions() as session, session.begin():
            owner = Owner(telegram_id=-(nonce.int % 1_000_000_000))
            session.add(owner)
            await session.flush()
            owner_id = owner.id
            bot = ManagedBot(owner_id=owner.id, public_id=nonce, telegram_id=owner.telegram_id,
                display_name="Numeric snapshots", token_ciphertext="test", webhook_secret="test", path_secret="test")
            session.add(bot)
            await session.flush()
            bot_id = bot.id
            channel = Channel(connection_enabled=True, is_active=True, bot_id=bot.id, telegram_id=owner.telegram_id, title="Test")
            contact = Contact(bot_id=bot.id, telegram_id=owner.telegram_id)
            flow = ContentFlow(bot_id=bot.id, name="Test", kind="welcome")
            session.add_all([channel, contact, flow])
            await session.flush()
            version = ContentFlowVersion(flow_id=flow.id, version=1, status="published", author_telegram_id=1)
            session.add(version)
            await session.flush()
            session.add(FlowDelivery(bot_id=bot.id, channel_id=channel.id, contact_id=contact.id,
                version_id=version.id, event_key=nonce.hex, status="completed", created_at=since))
            day = since.astimezone(ZoneInfo("Europe/Minsk")).date()
            session.add_all([
                DeliveryHistoryDaily(bot_id=bot.id, channel_id=channel.id, version_id=version.id,
                    day=day, status="completed", kind="welcome", count=3_000_000_000),
                DeliveryHistoryDaily(bot_id=bot.id, channel_id=channel.id, version_id=version.id,
                    day=day, status="failed", kind="welcome", count=4),
                DeliveryHistoryDaily(bot_id=bot.id, channel_id=channel.id, version_id=version.id,
                    day=day, status="cancelled", kind="farewell", count=9),
            ])
        async with sessions() as session:
            data = await sample(session, "hello", "usage", params)
            expected = [dict(row) for row in (await session.execute(text(QUERIES["hello_usage"]), params)).mappings()]
        totals = {row["status"]: row["value"] for row in data["totals"]}
        prior = {row["status"]: row["value"] for row in before["totals"]}
        assert totals["completed"] - prior.get("completed", 0) == 3_000_000_001
        assert totals["failed"] - prior.get("failed", 0) == 4
        assert totals.get("cancelled", 0) == prior.get("cancelled", 0)
        assert totals == {row["status"]: row["value"] for row in expected}
        assert all(type(row["value"]) is int for row in data["totals"] + data["series"])
        assert sum(totals.values()) == sum(row["value"] for row in data["series"])
        cache = Cache()
        await publish(sessions, cache, key, data, now)
        async with sessions() as session:
            stored = await session.scalar(select(DashboardSnapshot.payload).where(DashboardSnapshot.key == key))
        cached = json.loads(cache.value)["data"]
        assert cached == stored
        for payload in (stored, cached):
            assert all(type(row["value"]) is int for row in payload["totals"] + payload["series"])
            assert sum(row["value"] for row in payload["totals"]) == sum(row["value"] for row in payload["series"])
    finally:
        async with sessions() as session, session.begin():
            await session.execute(delete(DashboardSnapshot).where(DashboardSnapshot.key == key))
            if bot_id:
                await session.execute(delete(DeliveryHistoryDaily).where(DeliveryHistoryDaily.bot_id == bot_id))
                await session.execute(delete(FlowDelivery).where(FlowDelivery.bot_id == bot_id))
            if owner_id:
                await session.execute(delete(Owner).where(Owner.id == owner_id))
        await engine.dispose()
