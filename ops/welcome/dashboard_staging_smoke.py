"""Isolated dashboard SQL and fake-Telegram staging release gate; emits aggregates only."""

import asyncio
import json
import os
import time
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from aiogram.enums import ChatType
from gramly_welcome import (
    dashboard_collect,
    dashboard_snapshots,
    view_analysis,
    view_bot,
    view_private,
)
from gramly_welcome.config import get_settings
from gramly_welcome.models import (
    Base,
    DashboardSnapshot,
    Owner,
    OwnerServiceActivity,
    ViewAnalysisRequest,
    ViewCollection,
    ViewCollectionItem,
    ViewMtprotoAccount,
    ViewPrivateChannel,
    ViewUserState,
)
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def main():
    url = os.getenv("WELCOME_TEST_DATABASE_URL")
    if not url:
        from sqlalchemy.engine import make_url

        source = make_url(get_settings().database_url)
        assert source.database == "gramly_welcome_staging", (
            "Synthetic smoke requires staging database"
        )
        url = source.set(
            host="gramly-crm-postgres-rw.gramly-crm.svc.cluster.local", port=5432
        )
    schema = "dashboard_smoke_" + uuid.uuid4().hex
    engine = create_async_engine(
        url,
        pool_size=10,
        max_overflow=0,
        connect_args={"server_settings": {"search_path": schema}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    checks = 0

    class Offline:
        async def mget(self, _keys):
            raise OSError("synthetic cache outage")

        async def aclose(self):
            pass

    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.run_sync(Base.metadata.create_all)
        now = datetime.now(UTC)
        async with sessions() as s, s.begin():
            s.add_all(
                [
                    Owner(id=1, telegram_id=1001),
                    Owner(id=2, telegram_id=1002),
                    DashboardSnapshot(
                        key="view:tracking", payload={}, collected_at=now
                    ),
                    ViewMtprotoAccount(
                        id=1,
                        telegram_id=2001,
                        label="synthetic",
                        encrypted_session="no-live-session",
                        status="active",
                    ),
                ]
            )
            await s.flush()
            s.add_all(
                [
                    OwnerServiceActivity(
                        owner_id=1, service="hello", first_seen_at=now
                    ),
                    OwnerServiceActivity(
                        owner_id=2, service="hello", first_seen_at=now
                    ),
                    OwnerServiceActivity(owner_id=1, service="view", first_seen_at=now),
                    ViewCollection(id=1, owner_id=1, name="synthetic"),
                    ViewPrivateChannel(
                        owner_id=1,
                        channel_id=-1009,
                        account_id=1,
                        invite_ciphertext="synthetic",
                        invite_fingerprint="synthetic",
                        title="synthetic",
                        status="active",
                    ),
                ]
            )
            await s.flush()
            s.add_all(
                [
                    ViewCollectionItem(
                        collection_id=1,
                        channel_id=-1001,
                        username="channelone",
                        title="one",
                    ),
                    ViewCollectionItem(
                        collection_id=1,
                        channel_id=-1002,
                        username="badchannel",
                        title="bad",
                    ),
                    ViewUserState(owner_id=1),
                ]
            )

        async def lookup(username):
            if username == "badchannel":
                raise ValueError("synthetic bad target")
            return (-1001, username, "synthetic", 100, now)

        fake = SimpleNamespace(
            answer_callback_query=AsyncMock(),
            get_chat=AsyncMock(
                return_value=SimpleNamespace(
                    type=ChatType.CHANNEL,
                    id=-1003,
                    username="channelthree",
                    title="synthetic",
                )
            ),
        )
        with ExitStack() as patches:
            for module in (view_bot, view_analysis):
                patches.enter_context(patch.object(module, "session_factory", sessions))
            patches.enter_context(patch.object(view_bot, "view_bot", lambda: fake))
            for name in (
                "_send",
                "_send_channel_detail",
                "_send_batch_summary",
                "_send_hello_promo",
                "_collect_public_if_needed",
            ):
                patches.enter_context(patch.object(view_bot, name, AsyncMock()))
            gate = AsyncMock(return_value=True)
            available = AsyncMock(return_value=True)
            patches.enter_context(patch.object(view_bot, "_gate", gate))
            patches.enter_context(
                patch.object(view_bot, "analytics_available", available)
            )
            patches.enter_context(
                patch.object(view_bot, "_public_channel_data", lookup)
            )
            patches.enter_context(
                patch.object(
                    view_bot,
                    "connect_private",
                    AsyncMock(return_value=(-1009, "synthetic", 100, now)),
                )
            )
            patches.enter_context(
                patch.object(
                    view_private,
                    "analyze_saved_private",
                    AsyncMock(return_value=("synthetic", 100, now)),
                )
            )
            patches.enter_context(
                patch.object(
                    view_bot, "_report_for", AsyncMock(return_value=SimpleNamespace())
                )
            )

            async def update_view(
                update_id,
                text_value="",
                callback="",
                forward=None,
                reset=True,
                attempt=1,
            ):
                if reset:
                    async with sessions() as s, s.begin():
                        await s.execute(
                            update(ViewUserState)
                            .where(ViewUserState.owner_id == 1)
                            .values(last_analysis_at=None)
                        )
                message = {
                    "from": {"id": 1001, "is_bot": False, "first_name": "Synthetic"},
                    "chat": {"id": 1001},
                    "text": text_value,
                }
                if forward:
                    message["forward_origin"] = forward
                payload = (
                    {"update_id": update_id, "message": message}
                    if not callback
                    else {
                        "update_id": update_id,
                        "callback_query": {
                            "id": str(update_id),
                            "from": message["from"],
                            "message": {"chat": message["chat"]},
                            "data": callback,
                        },
                    }
                )
                await view_bot.process_view_update(payload, attempt_number=attempt)

            await update_view(1, "@channelone")
            await update_view(2, "@channelone @badchannel")
            await update_view(
                3,
                forward={
                    "type": "channel",
                    "chat": {"id": -1001, "username": "channelone"},
                },
            )
            await update_view(4, forward={"type": "channel", "chat": {"id": -1009}})
            await update_view(5, callback="view:collection:analyze:1")
            await update_view(6, callback="view:refresh:-1009")
            await update_view(7, "https://t.me/+synthetic")
            await update_view(8, "/start")
            await update_view(9, callback="view:menu")
            gate.return_value = False
            await update_view(10, "@channelone")
            gate.return_value = True
            available.return_value = False
            await update_view(11, "@channelone")
            available.return_value = True
            await update_view(1, "@channelone", attempt=2)
            await update_view(12, "@channelone", reset=False)
            async with sessions() as s, s.begin():
                await s.execute(
                    update(ViewUserState)
                    .where(ViewUserState.owner_id == 1)
                    .values(pending_action="collection_add:1")
                )
            await update_view(13, "@channelthree")
            async with sessions() as s:
                assert await s.scalar(
                    select(ViewCollectionItem.id).where(
                        ViewCollectionItem.collection_id == 1,
                        ViewCollectionItem.channel_id == -1003,
                    )
                )
                receipts = list(
                    await s.scalars(
                        select(ViewAnalysisRequest).order_by(
                            ViewAnalysisRequest.update_id
                        )
                    )
                )
            assert [r.update_id for r in receipts] == list(range(1, 8)), [
                r.update_id for r in receipts
            ]
            assert [r.status for r in receipts] == [
                "completed",
                "partial",
                "completed",
                "completed",
                "partial",
                "completed",
                "completed",
            ]
            assert [r.kind for r in receipts] == [
                "channel",
                "network",
                "channel",
                "channel",
                "network",
                "channel",
                "channel",
            ]
            checks += 10
        maxima = {}
        for product in ("hello", "view"):
            for days in (7, 30, 90):
                params = {
                    "since": dashboard_collect.period(days, now),
                    "until": datetime.now(UTC),
                    "days": days,
                    "product": product,
                }
                for block in (
                    ("users", "usage", "finance", "advertising", "legacy")
                    if product == "hello"
                    else ("users", "usage")
                ):
                    start = time.monotonic()
                    async with sessions() as s, s.begin():
                        await s.execute(
                            text(
                                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                            )
                        )
                        await s.execute(text("SET LOCAL statement_timeout='2s'"))
                        async with asyncio.timeout(2.5):
                            data = await dashboard_collect.sample(
                                s, product, block, params
                            )
                    maxima[block] = max(maxima.get(block, 0), time.monotonic() - start)
                    if block == "users":
                        assert data["total"] == (2 if product == "hello" else 1)
                    async with sessions() as s, s.begin():
                        s.add(
                            DashboardSnapshot(
                                key=dashboard_snapshots.snapshot_key(
                                    product, days, block
                                ),
                                payload=json.loads(json.dumps(data, default=str)),
                                collected_at=now,
                            )
                        )
                    checks += 1
        statements = []

        def recorded(_connection, _cursor, statement, *_args):
            statements.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", recorded)

        async def writer():
            for i in range(10):
                async with sessions() as s, s.begin():
                    await s.execute(
                        update(ViewUserState)
                        .where(ViewUserState.owner_id == 1)
                        .values(pending_action=str(i))
                    )

        async def read():
            async with sessions() as s:
                return await dashboard_snapshots.read_dashboard(s, "view", 30)

        with patch.object(dashboard_snapshots, "diagnostic_redis", Offline):
            results = await asyncio.gather(*(read() for _ in range(50)), writer())
        assert all(r["blocks"]["usage"]["data"]["totals"] for r in results[:-1])
        selects = [sql for sql in statements if sql.lstrip().startswith("SELECT")]
        assert len(selects) == 50 and all(
            "FROM dashboard_snapshot" in sql for sql in selects
        )
        async with sessions() as s, s.begin():
            await s.execute(text("SET LOCAL enable_seqscan=off"))
            plan = await s.execute(
                text(
                    "EXPLAIN SELECT payload FROM dashboard_snapshot WHERE key='view:30:usage'"
                )
            )
            assert "Index Scan" in " ".join(str(r[0]) for r in plan)
        checks += 3
        async with sessions() as s, s.begin():
            await s.execute(text("SET LOCAL statement_timeout='2s'"))
            try:
                await s.execute(text("SELECT pg_sleep(3)"))
            except DBAPIError as exc:
                assert (
                    "cancel" in type(exc).__name__.lower()
                    or "cancel" in str(type(exc.__cause__)).lower()
                    or "timeout" in str(exc).lower()
                )
            else:
                raise AssertionError("SQL timeout was not enforced")
        checks += 1

        def prom_response(request):
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {
                        "result": [
                            {
                                "metric": {"dashboard_metric": "owner_p95"},
                                "values": [[now.timestamp(), "NaN"]],
                            }
                        ]
                    },
                },
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(prom_response)
        ) as client:
            prom = await dashboard_collect.collect_prom(client, "hello", 24, now)
            assert (
                prom["series"]["owner_p95"][0]["value"] is None
                and prom["series"]["webhook_p99"] == []
            )
        checks += 1
        print(
            json.dumps(
                {
                    "dashboard_staging_checks": checks,
                    "sql_block_max_seconds": {
                        k: round(v, 3) for k, v in maxima.items()
                    },
                    "parallel_readers": 50,
                    "heavy_sql_from_readers": 0,
                    "synthetic_telegram": True,
                }
            )
        )
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
