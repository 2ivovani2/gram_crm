"""Bounded snapshot staging gate: isolated schema, synthetic rows, no providers."""
import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMediaGroup
from gramly_welcome import dashboard_collect
from gramly_welcome.admin_dashboard_metrics import legacy_dashboard
from gramly_welcome.config import get_settings
from gramly_welcome.models import (
    Base,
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
from gramly_welcome.telegram_errors import delivery_failure_scope, normalize_bad_request
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def main():
    url = make_url(get_settings().database_url)
    local = url.host in {"127.0.0.1", "localhost"} and url.database == "gramly_dashboard_test"
    assert local or url.database == "gramly_welcome_staging", "Isolated staging database required"
    if not local:
        url = url.set(host="gramly-crm-postgres-rw.gramly-crm.svc.cluster.local", port=5432)
    schema = "dashboard_sampler_" + uuid4().hex
    engine = create_async_engine(url, pool_size=1, max_overflow=0,
        connect_args={"server_settings": {"search_path": schema, "statement_timeout": "2000", "lock_timeout": "1000"}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    boundary = dashboard_collect.period(7, now)
    history_reads = []
    source_seconds = []

    def record(_connection, _cursor, statement, *_args):
        if "LEFT OUTER JOIN (SELECT DISTINCT delivery_operation.flow_delivery_id" in statement:
            history_reads.append(statement)

    def ordered(values):
        return sorted(values, key=lambda item: (str(item.get("date", "")), item["status"]))

    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add(Owner(id=1, telegram_id=1))
            await session.flush()
            session.add(ManagedBot(id=1, owner_id=1, public_id=uuid4(), telegram_id=10,
                display_name="Synthetic", token_ciphertext="synthetic", webhook_secret="synthetic", path_secret="synthetic"))
            await session.flush()
            session.add_all([Channel(connection_enabled=True, is_active=True, id=1, bot_id=1, telegram_id=-1, title="Synthetic"),
                Contact(id=1, bot_id=1, telegram_id=20, bot_started=True, personal_dialog_started_at=boundary),
                ContentFlow(id=1, bot_id=1, name="Welcome", kind="welcome"),
                ContentFlow(id=2, bot_id=1, name="Farewell", kind="farewell"),
                DashboardSnapshot(key="view:tracking", payload={}, collected_at=now)])
            await session.flush()
            session.add_all([ContentFlowVersion(id=n, flow_id=n, version=1, status="published", author_telegram_id=1)
                for n in (1, 2)])
            await session.flush()
            session.add_all([FlowDelivery(id=n, bot_id=1, channel_id=1, contact_id=1, version_id=version,
                event_key=f"synthetic:{n}", status=status, created_at=created)
                for n, version, status, created in [(1, 1, "completed", boundary),
                    (2, 1, "partial", boundary-timedelta(microseconds=1)), (3, 2, "failed", boundary)]])
            session.add(DeliveryHistoryDaily(bot_id=1, channel_id=1, version_id=1,
                day=boundary.astimezone(ZoneInfo("Europe/Minsk")).date(), kind="welcome",
                status="completed", count=3_000_000_000, expired_window_count=2))
        event.listen(engine.sync_engine, "before_cursor_execute", record)
        started = time.monotonic()
        sources = await dashboard_collect.collect_sources(sessions, now)
        source_seconds.append(round(time.monotonic()-started, 3))
        assert all(value is not None for value in sources.values())
        assert len(history_reads) == 1
        history_reads.clear()
        for days in (7, 30, 90):
            params = {"since": dashboard_collect.period(days, now), "until": now, "days": days, "product": "hello"}
            async with sessions() as session:
                expected = await legacy_dashboard(session, days, as_of=now)
                old_usage = await dashboard_collect.sample(session, "hello", "usage", params)
            history_reads.clear()
            async with asyncio.timeout(2.5), sessions() as session, session.begin():
                await session.execute(text("SET TRANSACTION READ ONLY"))
                measured = await dashboard_collect.sample(session, "hello", "legacy", params, sources)
                usage = await dashboard_collect.sample(session, "hello", "usage", params, sources)
            assert measured == expected
            assert ordered(usage.pop("series")) == ordered(old_usage.pop("series"))
            assert ordered(usage.pop("totals")) == ordered(old_usage.pop("totals"))
            assert usage == old_usage and not history_reads
        cache = AsyncMock()
        cache.set.return_value = True
        old_time = now-timedelta(hours=1)
        await dashboard_collect.publish(sessions, cache, "hello:7:usage", {"previous": 42}, old_time)
        async def failed_activation(_session, _now):
            raise TimeoutError("synthetic")
        with patch("gramly_welcome.admin_dashboard_metrics.dashboard_activation", failed_activation):
            failed_sources = await dashboard_collect.collect_sources(sessions, now)
        assert failed_sources["activation"] is None and failed_sources["history"] is not None
        broken = {**sources, "history": None}
        with patch.object(dashboard_collect, "diagnostic_redis", lambda **_: cache), \
                patch.object(dashboard_collect, "build_engine", lambda _: engine), \
                patch.object(dashboard_collect, "async_sessionmaker", lambda *_, **__: sessions), \
                patch.object(dashboard_collect, "collect_sources", AsyncMock(return_value=broken)), \
                patch.object(dashboard_collect, "collect_prom", AsyncMock(return_value={"series": {}})):
            await dashboard_collect.collect()
        async with sessions() as session:
            previous = await session.get(DashboardSnapshot, "hello:7:usage")
            assert previous.payload == {"previous": 42} and previous.collected_at == old_time
        for message, expected in [("VIDEO_CONTENT_TYPE_INVALID", "telegram_invalid_media"),
                                  ("IMAGE_PROCESS_FAILED", "telegram_media_processing_error"),
                                  ("USER_ID_INVALID", "telegram_recipient_unavailable"),
                                  ("unrecognized synthetic provider error", "telegram_bad_request")]:
            reason = normalize_bad_request(TelegramBadRequest(method=SendMediaGroup(chat_id=1, media=[]), message=message))
            assert reason == expected
            if expected in {"telegram_recipient_unavailable", "telegram_bad_request"}:
                assert delivery_failure_scope(reason) == "unknown"
        print(json.dumps({"synthetic_staging": True, "shared_history_reads": 1,
            "periods_identical": [7, 30, 90], "failed_source_preserves_snapshot": True,
            "source_seconds": source_seconds, "safe_error_categories": True, "provider_calls": 0}))
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
