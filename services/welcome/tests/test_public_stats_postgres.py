from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy import delete, event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import dashboard_collect, public_stats
from gramly_welcome.models import (
    Base,
    Contact,
    ContactRegistryState,
    DashboardSnapshot,
    FeatureFlag,
    ManagedBot,
    Owner,
)
from gramly_welcome.retention_stats import register_contacts

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="Isolated PostgreSQL required")
REGISTRY_KEY = "synthetic-stable-registry-key-for-tests"


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[async_sessionmaker[Any]]:
    assert DATABASE_URL
    schema = "public_stats_" + uuid.uuid4().hex
    engine = create_async_engine(DATABASE_URL, pool_size=2, max_overflow=0,
        connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(public_stats, "get_settings", lambda: SimpleNamespace(
        contact_registry_hmac_key=REGISTRY_KEY, interface_bot_username="gramly_bot",
        view_bot_username="gramly_view_bot", interface_bot_token="123:synthetic"))
    try:
        async with engine.begin() as c:
            await c.execute(text(f'CREATE SCHEMA "{schema}"'))
            await c.run_sync(Base.metadata.create_all)
        now = datetime.now(UTC)
        start = (now.astimezone(public_stats.MINSK) - timedelta(days=6)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        async with sessions() as s, s.begin():
            s.add(Owner(id=1, telegram_id=11))
            await s.flush()
            s.add_all([ManagedBot(id=i, owner_id=1, telegram_id=i * 10, public_id=uuid.uuid4(),
                display_name="synthetic", token_ciphertext="synthetic", path_secret="synthetic",
                webhook_secret="synthetic") for i in (1, 2)])
            await s.flush()
            s.add_all([Contact(bot_id=i, telegram_id=777) for i in (1, 2)])
            assert await register_contacts(s, [(10, 777, now), (20, 777, now), (10, 777, now)], REGISTRY_KEY) == 2
            registry = await s.get(ContactRegistryState, 1)
            assert registry
            registry.complete = True
            s.add_all([FeatureFlag(key="required_news_channel", enabled=True, config={"channel_id": -1001}),
                FeatureFlag(key=public_stats.FLAG, enabled=True, config={"channel_id": -1001, "status": "ready"})])
            for key in public_stats.SNAPSHOTS:
                payload = {"total": 1, "series": [], "period_start": start.isoformat(), "totals": []}
                s.add(DashboardSnapshot(key=key, collected_at=now, payload=payload))
        yield sessions
    finally:
        async with engine.begin() as c:
            await c.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def test_snapshot_reads_permanent_contacts_and_bounded_channel_index(
    store: async_sessionmaker[Any],
) -> None:
    engine = store.kw["bind"]
    async with store() as s, s.begin():
        await s.execute(text("INSERT INTO view_channel_snapshot(channel_id,username,title,observed_at) "
            "SELECT i%300,'synthetic','synthetic',now() FROM generate_series(1,50000) i"))
    async with engine.connect() as c:
        c = await c.execution_options(isolation_level="AUTOCOMMIT")
        await c.execute(text("VACUUM ANALYZE view_channel_snapshot"))
    statements: list[str] = []
    def capture(_c: Any, _cur: Any, sql: str, _p: Any, _ctx: Any, _many: Any) -> None:
        statements.append(sql)
    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        started = time.monotonic()
        data = await public_stats.snapshot(store, {"owners_total": 1}, datetime.now(UTC))
        elapsed = time.monotonic() - started
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert data["users"] == 1 and data["view_users"] == 1
    assert data["contacts"] == 2 and data["view_channels"] == 300
    assert data["view_analyses"] == 0 and elapsed < 2.5
    assert not any("FROM contact\n" in sql or "FROM contact " in sql for sql in statements)
    async with store() as s, s.begin():
        await s.execute(delete(Contact))
    again = await public_stats.snapshot(store, {"owners_total": 1}, datetime.now(UTC))
    assert again["contacts"] == 2
    async with engine.connect() as c:
        plan = (await c.execute(text("EXPLAIN (ANALYZE,FORMAT JSON) SELECT count(DISTINCT channel_id) "
                                     "FROM view_channel_snapshot"))).scalar_one()[0]
        assert plan["Plan"]["Plans"][0]["Node Type"] == "Index Only Scan"
    print(json.dumps({"view_history_rows": 50000, "snapshot_ms": round(elapsed * 1000, 2),
                      "channel_count_plan": plan}))


async def test_incomplete_registry_and_stale_sources_preserve_previous_snapshot(
    store: async_sessionmaker[Any],
) -> None:
    before = await public_stats.snapshot(store, {"owners_total": 1}, datetime.now(UTC))
    async with store() as s, s.begin():
        row = await s.get(ContactRegistryState, 1)
        assert row
        row.complete = False
    with pytest.raises(ValueError, match="registry incomplete"):
        await public_stats.snapshot(store, {"owners_total": 1}, datetime.now(UTC))
    async with store() as s, s.begin():
        row = await s.get(ContactRegistryState, 1)
        assert row
        row.complete = True
        source = await s.get(DashboardSnapshot, public_stats.SNAPSHOTS[0])
        assert source
        source.collected_at = datetime.now(UTC) - timedelta(minutes=11)
    with pytest.raises(ValueError, match="source stale"):
        await public_stats.snapshot(store, {"owners_total": 1}, datetime.now(UTC))
    async with store() as s:
        row = await s.get(DashboardSnapshot, public_stats.KEY)
        assert row and row.payload == before


async def test_parallel_initial_send_claims_once_without_holding_transaction(
    store: async_sessionmaker[Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = await public_stats.snapshot(store, {"owners_total": 1}, datetime.now(UTC))
    config = {"channel_id": -1001, "status": "ready"}
    async def sent(*_args: Any, **_kwargs: Any) -> Any:
        async with store() as s, s.begin():
            # This would fail if the sending-marker transaction spanned Telegram I/O.
            row = await s.get(FeatureFlag, public_stats.FLAG, with_for_update={"nowait": True})
            assert row and row.config["status"] == "sending"
        return {"message_id": 901}
    request = AsyncMock(side_effect=sent)
    monkeypatch.setattr(public_stats, "telegram", request)
    await asyncio.gather(*(public_stats.deliver(store, AsyncMock(), config, data, datetime.now(UTC)) for _ in range(2)))
    request.assert_awaited_once()
    async with store() as s:
        row = await s.get(FeatureFlag, public_stats.FLAG)
        assert row and row.config["message_id"] == 901 and row.config["status"] == "active"


@pytest.mark.parametrize("status,changed_channel", [("sending", False), ("uncertain", False), ("ready", True)])
async def test_restart_and_changed_channel_never_create_another_post(
    store: async_sessionmaker[Any], monkeypatch: pytest.MonkeyPatch, status: str, changed_channel: bool,
) -> None:
    async with store() as s, s.begin():
        row = await s.get(FeatureFlag, public_stats.FLAG)
        assert row
        row.config = {"channel_id": -1002 if changed_channel else -1001, "status": status}
    create_client = Mock()
    monkeypatch.setattr(httpx, "AsyncClient", create_client)
    await public_stats.update_post(store, {"owners_total": 1}, datetime.now(UTC))
    create_client.assert_not_called()
    async with store() as s:
        row = await s.get(FeatureFlag, public_stats.FLAG)
        assert row and row.enabled is False


async def test_concurrent_operator_pause_is_not_overwritten(store: async_sessionmaker[Any]) -> None:
    before = {"channel_id": -1001, "status": "ready"}
    async with store() as s, s.begin():
        row = await s.get(FeatureFlag, public_stats.FLAG)
        assert row
        row.enabled = False
        row.config = {**before, "status": "paused", "reason": "operator"}
    assert not await public_stats.save_state(store, before, {**before, "message_id": 901})
    async with store() as s:
        row = await s.get(FeatureFlag, public_stats.FLAG)
        assert row and not row.enabled and row.config["reason"] == "operator"
        assert "message_id" not in row.config


async def test_optional_publisher_failure_does_not_interrupt_collector(
    store: async_sessionmaker[Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    publish = AsyncMock(side_effect=RuntimeError("synthetic"))
    monkeypatch.setattr(public_stats, "update_post", publish)
    await dashboard_collect.update_public_post(store, None, datetime.now(UTC))
    publish.assert_awaited_once()
