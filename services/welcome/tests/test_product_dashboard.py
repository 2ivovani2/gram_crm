from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from gramly_welcome import dashboard_snapshots, view_analysis
from gramly_welcome.dashboard_collect import period
from gramly_welcome.models import Owner, ViewAnalysisRequest


def test_dashboard_period_uses_minsk_midnight_including_today() -> None:
    now = datetime(2026, 10, 7, 22, 30, tzinfo=UTC)
    assert period(7, now) == datetime(2026, 10, 1, 21, tzinfo=UTC)
    assert period(30, now) == datetime(2026, 9, 8, 21, tzinfo=UTC)


@pytest.mark.asyncio
async def test_fifty_cached_dashboard_requests_never_run_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    class Cache:
        async def mget(self, keys: list[str]) -> list[str]:
            import json

            return [json.dumps({"data": {}, "collected_at": datetime.now(UTC).isoformat()}) for _ in keys]

        async def aclose(self) -> None:
            pass

    class NoSQL:
        async def scalars(self, _query: Any) -> None:
            pytest.fail("HTTP cache hit attempted database analytics")

    monkeypatch.setattr(dashboard_snapshots, "diagnostic_redis", Cache)
    result = await asyncio.gather(
        *(dashboard_snapshots.read_dashboard(cast(AsyncSession, NoSQL()), "hello", 30) for _ in range(50))
    )
    assert all(row["product"] == "hello" for row in result)


@pytest.mark.asyncio
async def test_cache_and_database_outage_returns_unknown_not_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy.exc import SQLAlchemyError

    class Broken:
        async def mget(self, _keys: list[str]) -> None:
            raise OSError("cache offline")

        async def aclose(self) -> None:
            pass

    class NoDatabase:
        async def scalars(self, _query: Any) -> None:
            raise SQLAlchemyError("database offline")

        async def rollback(self) -> None:
            pass

    monkeypatch.setattr(dashboard_snapshots, "diagnostic_redis", Broken)
    result = await dashboard_snapshots.read_dashboard(NoDatabase(), "view", 90)  # type: ignore[arg-type]
    assert result["blocks"]["users"] == {"data": None, "collected_at": None, "stale": True}  # type: ignore[index]


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")
async def test_receipt_deduplicates_recovery_and_fences_old_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    nonce = uuid.uuid4().int % 1_000_000_000
    owner_id = 0
    try:
        async with sessions() as session, session.begin():
            owner = Owner(telegram_id=-nonce)
            session.add(owner)
            await session.flush()
            owner_id = owner.id
        monkeypatch.setattr(view_analysis, "session_factory", sessions)
        first = view_analysis.start(-nonce)
        first.targets = 3
        token = view_analysis.observation.set(first)
        async with sessions() as session, session.begin():
            await view_analysis.accept(session, owner_id, datetime.now(UTC))
        first.successful = 3
        await view_analysis.finish(first, True)
        second = view_analysis.start(-nonce, 2)
        second.targets = 3
        view_analysis.observation.set(second)
        async with sessions() as session, session.begin():
            assert await view_analysis.recovered(session, owner_id)
            await view_analysis.accept(session, owner_id, datetime.now(UTC))
        stale = view_analysis.start(-nonce, 1)
        stale.targets = 3
        view_analysis.observation.set(stale)
        async with sessions() as session, session.begin():
            await view_analysis.accept(session, owner_id, datetime.now(UTC))
        assert not stale.accepted
        view_analysis.observation.set(second)
        await view_analysis.finish(first, False)
        async with sessions() as session:
            row = await session.get(ViewAnalysisRequest, -nonce)
            assert row and row.status == "processing" and row.attempt == second.attempt
        second.successful = 2
        second.failed = 1
        await view_analysis.finish(second, False)
        await view_analysis.finish(first, False)
        async with sessions() as session:
            rows = (
                await session.scalars(
                    select(ViewAnalysisRequest).where(ViewAnalysisRequest.update_id == -nonce)
                )
            ).all()
            assert len(rows) == 1 and rows[0].status == "partial" and rows[0].target_count == 3
        view_analysis.observation.reset(token)
    finally:
        if owner_id:
            from sqlalchemy import delete

            async with sessions() as session, session.begin():
                await session.execute(delete(Owner).where(Owner.id == owner_id))
        await engine.dispose()


@pytest.mark.asyncio
async def test_view_home_explains_admission_without_sending_telegram(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            pass

        async def get(self, *_args: Any) -> None:
            return None

        def begin(self) -> Session:
            return self

    sent = []

    async def owner(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(id=1)

    async def gate(*_args: Any, **_kwargs: Any) -> bool:
        return True

    async def send(_chat: int, message: str, **_kwargs: Any) -> None:
        sent.append(message)

    monkeypatch.setattr(view_bot, "session_factory", Session)
    monkeypatch.setattr(view_bot, "owner_from_telegram", owner)
    monkeypatch.setattr(view_bot, "_gate", gate)
    monkeypatch.setattr(view_bot, "_send", send)
    monkeypatch.setattr(view_bot, "get_settings", lambda: SimpleNamespace(interface_bot_username="hello_bot"))
    await view_bot.process_view_update(
        {
            "update_id": 123,
            "message": {
                "from": {"id": 1, "is_bot": False, "first_name": "Test"},
                "chat": {"id": 1},
                "text": "/start",
            },
        }
    )
    assert "БЕЗ ОДОБРЕНИЯ АДМИНИСТРАТОРА" in sent[0]
    assert "ВАЖНО: АНАЛИЗИРУЕМ ТОЛЬКО ОТКРЫТЫЕ КАНАЛЫ" in sent[0]


@pytest.mark.asyncio
async def test_prometheus_measures_each_fixed_metric_and_nan_is_missing() -> None:
    import httpx

    from gramly_welcome import dashboard_collect

    calls = []

    def response(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url.params["timeout"] == "2s"
        assert int(request.url.params["step"]) >= 168 * 3600 / 200
        assert "dashboard_metric" in request.url.params["query"]
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "result": [
                        {"metric": {"dashboard_metric": "owner_p95"}, "values": [[1, "NaN"], [2, "1.5"]]}
                    ]
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        result = await dashboard_collect.collect_prom(client, "hello", 168, datetime.now(UTC))
    assert len(calls) == len(dashboard_collect.PROM["hello"])
    assert [request.url.params["query"] for request in calls] == [
        f'label_replace(({value}), "dashboard_metric", "{name}", "", "")'
        for name, value in dashboard_collect.PROM["hello"].items()
    ]
    assert len({request.url.params["start"] for request in calls}) == 1
    assert len({request.url.params["end"] for request in calls}) == 1
    assert result["series"]["owner_p95"][0]["value"] is None
    assert result["series"]["owner_p95"][1]["value"] == 1.5
    assert result["series"]["webhook_p99"] == []


@pytest.mark.asyncio
async def test_late_prometheus_failure_does_not_return_partial_snapshot() -> None:
    import httpx

    from gramly_welcome import dashboard_collect

    calls = []

    def response(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 3:
            raise httpx.ReadTimeout("fixture timeout", request=request)
        return httpx.Response(200, json={"status": "success", "data": {"result": []}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        with pytest.raises(httpx.ReadTimeout):
            await dashboard_collect.collect_prom(client, "hello", 168, datetime.now(UTC))
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_collector_allows_bounded_cold_cache_connect_without_changing_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, Mock

    from gramly_welcome import dashboard_collect
    from gramly_welcome.queue_metrics import diagnostic_redis

    cache = AsyncMock()
    cache.set.return_value = False
    factory = Mock(return_value=cache)
    monkeypatch.setattr(dashboard_collect, "diagnostic_redis", factory)
    await dashboard_collect.collect()
    factory.assert_called_once_with(connect_timeout=1)
    worker_cache = diagnostic_redis()
    assert worker_cache.connection_pool.connection_kwargs["socket_connect_timeout"] == 0.2
    await worker_cache.aclose()


def test_collector_sql_helpers_do_not_load_editor_dependencies() -> None:
    import os
    import subprocess
    import sys

    subprocess.run(
        [sys.executable, "-c", "import sys; from gramly_welcome.admin_dashboard_metrics import advertising_delivery_status, legacy_dashboard; assert 'gramly_welcome.message_catalog' not in sys.modules; assert 'gramly_welcome.advertising' not in sys.modules"],
        env=os.environ.copy(), check=True,
    )


def test_collector_sources_do_not_load_aiogram() -> None:
    import subprocess
    import sys

    code = """
import asyncio
import sys
from datetime import UTC, datetime
from gramly_welcome import admin_dashboard_metrics, dashboard_collect, public_stats
from gramly_welcome.db import database_failure_category

def no_database():
    raise AssertionError("Database operations forbidden")

sources = asyncio.run(dashboard_collect.collect_sources(no_database, datetime.now(UTC)))
assert all(value is None for value in sources.values())
assert database_failure_category(ValueError()) == "not_database_error"
assert "aiogram" not in sys.modules
"""
    subprocess.run([sys.executable, "-c", code], env=os.environ.copy(),
                   capture_output=True, check=True, timeout=10)


@pytest.mark.asyncio
async def test_failed_shared_source_preserves_last_good_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from gramly_welcome import dashboard_collect

    cache = AsyncMock()
    cache.set.return_value = True
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.begin = MagicMock(return_value=session)
    sessions = MagicMock(return_value=session)
    engine = AsyncMock()
    monkeypatch.setattr(dashboard_collect, "diagnostic_redis", lambda **_: cache)
    monkeypatch.setattr(dashboard_collect, "build_engine", lambda _: engine)
    monkeypatch.setattr(dashboard_collect, "async_sessionmaker", lambda *_, **__: sessions)
    monkeypatch.setattr(dashboard_collect, "collect_sources", AsyncMock(return_value={"history": None}))
    real_sample = dashboard_collect.sample

    async def sample(session: Any, product: str, block: str, params: Any, sources: Any = None) -> Any:
        if product == "hello" and block in {"usage", "legacy"}:
            return await real_sample(session, product, block, params, sources)
        return {"existing": "data"}

    monkeypatch.setattr(dashboard_collect, "sample", sample)
    monkeypatch.setattr(dashboard_collect, "collect_prom", AsyncMock(side_effect=OSError("offline")))
    publish = AsyncMock()
    monkeypatch.setattr(dashboard_collect, "publish", publish)
    await dashboard_collect.collect()
    keys = [call.args[2] for call in publish.await_args_list]
    assert len(keys) == 15  # Six failed dependencies retain their existing snapshots.
    assert not any(key.endswith(":usage") and key.startswith("hello:") for key in keys)
    assert not any(key.endswith(":legacy") for key in keys)
    assert all("period_start" in call.args[3] for call in publish.await_args_list)
