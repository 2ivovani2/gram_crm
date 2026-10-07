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
