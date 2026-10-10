"""Synthetic history gate on a disposable local/CI PostgreSQL, never production."""

import asyncio
import json
import os
import time
import uuid
from datetime import UTC, datetime

from gramly_welcome.dashboard_collect import QUERIES, period, sample
from gramly_welcome.models import (
    AdCreative,
    Base,
    Channel,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    DashboardSnapshot,
    ManagedBot,
    Owner,
)
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def main() -> None:
    url = os.environ["WELCOME_TEST_DATABASE_URL"]
    assert make_url(url).host in {"localhost", "127.0.0.1", "postgres"}, "Isolated PostgreSQL required"
    count = int(os.getenv("DASHBOARD_HISTORY_ROWS", "530000"))
    assert 10000 <= count <= 600000
    schema = "dashboard_history_" + uuid.uuid4().hex
    engine = create_async_engine(url, pool_size=1, max_overflow=0,
        connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as c:
            await c.execute(text(f'CREATE SCHEMA "{schema}"'))
            await c.run_sync(Base.metadata.create_all)
        async with sessions() as s, s.begin():
            s.add(Owner(id=1, telegram_id=1))
            await s.flush()
            s.add(ManagedBot(id=1, public_id=uuid.uuid4(), owner_id=1, telegram_id=1,
                display_name="synthetic", token_ciphertext="synthetic", path_secret="synthetic", webhook_secret="synthetic"))
            await s.flush()
            s.add_all([Channel(connection_enabled=True, is_active=True, id=1, bot_id=1, telegram_id=-1, title="synthetic"),
                Contact(id=1, bot_id=1, telegram_id=2),
                ContentFlow(id=1, bot_id=1, name="welcome", kind="welcome"),
                ContentFlow(id=2, bot_id=1, name="farewell", kind="farewell"),
                AdCreative(id=1, name="synthetic", text="", entities=[]),
                DashboardSnapshot(key="view:tracking", payload={}, collected_at=datetime.now(UTC))])
            await s.flush()
            s.add_all([ContentFlowVersion(id=i, flow_id=i, version=1, status="published", author_telegram_id=1) for i in (1,2)])
            await s.flush()
            s.add(ContentStep(id=1, version_id=1, position=0, payload={}))
        async with sessions() as s, s.begin():
            await s.execute(text("INSERT INTO flow_delivery(id,bot_id,channel_id,contact_id,version_id,event_key,status,created_at) SELECT i,1,1,1,CASE WHEN i%10=0 THEN 2 ELSE 1 END,'synthetic:'||i,CASE WHEN i%2=0 THEN 'completed' ELSE 'failed' END,now()-(i%150)*interval '1 day' FROM generate_series(1,:count) AS i"), {"count": count})
            await s.execute(text("INSERT INTO delivery_operation(id,flow_delivery_id,step_id,position,operation_type,payload,media,status,attempts,due_at,error) SELECT i,i,1,0,'text','{}','[]','sent',0,now(),'' FROM generate_series(1,:count) AS i"), {"count": count})
            # A small active tail amid thousands of already final advertisements.
            await s.execute(text("INSERT INTO ad_impression(creative_id,creative_revision,owner_id,bot_id,channel_id,contact_id,flow_delivery_id,operation_id,public_token,status,destination_url,links,selected_at,click_count,error) SELECT 1,1,1,1,1,1,i,i,md5(i::text)::uuid,CASE WHEN i<=2 THEN 'scheduled' ELSE 'sent' END,'','[]',now(),0,'' FROM generate_series(1,4000) AS i"))
            await s.execute(text("UPDATE delivery_operation SET status='retry' WHERE id=1"))
            await s.execute(text("UPDATE delivery_operation SET status='failed' WHERE id=2"))
            await s.execute(text("CREATE INDEX ix_history_created ON flow_delivery(created_at,status)"))
        async with engine.connect() as c:
            c = await c.execution_options(isolation_level="AUTOCOMMIT")
            for table in ("flow_delivery", "delivery_operation", "ad_impression", "content_flow", "content_flow_version"):
                await c.execute(text("VACUUM ANALYZE " + table))
        report: dict[str, object] = {"synthetic": True, "flow_rows": count, "operation_rows": count, "advertisements": 4000}
        elapsed: dict[str, float] = {}
        plans: list[dict[str, object]] = []
        now = datetime.now(UTC)
        for days in (7,30,90):
            params = {"since": period(days, now), "until": now, "days": days, "product": "hello"}
            for block in ("usage", "advertising", "legacy"):
                started = time.monotonic()
                async with asyncio.timeout(2.5), sessions() as s, s.begin():
                    await s.execute(text("SET TRANSACTION READ ONLY"))
                    await s.execute(text("SET LOCAL statement_timeout='2s'"))
                    data = await sample(s, "hello", block, params)
                    if block == "usage":
                        assert sum(r["value"] for r in data["totals"]) == sum(r["value"] for r in data["series"])
                    if block == "advertising":
                        assert data["delivered"] == 3998 and sum(r["value"] for r in data["totals"]) == 4000
                    if block == "legacy":
                        assert data["activation_funnel"]["with_completed_delivery"] == 1
                elapsed[f"{days}:{block}"] = round(time.monotonic()-started, 3)
            async with asyncio.timeout(2.5), sessions() as s, s.begin():
                await s.execute(text("SET TRANSACTION READ ONLY"))
                await s.execute(text("SET LOCAL statement_timeout='2s'"))
                plan = (await s.execute(text("EXPLAIN (ANALYZE,FORMAT JSON) " + QUERIES["hello_series"]), params)).scalar_one()[0]
                def indexes(node: dict[str, object]) -> list[str]:
                    return ([str(node["Index Name"])] if "Index Name" in node else []) + [name for child in node.get("Plans", []) for name in indexes(child)]
                used = indexes(plan["Plan"])
                if days == 7:
                    assert "ix_flow_delivery_dashboard_version_created" in used
                plans.append({"days": days, "execution_ms": plan["Execution Time"], "indexes": used})
        report["block_seconds"] = elapsed
        report["plans"] = plans
        print(json.dumps(report))
    finally:
        async with engine.begin() as c:
            await c.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
