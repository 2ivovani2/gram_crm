from __future__ import annotations

import os
import time
import uuid
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import hello_capacity
from gramly_welcome.models import (
    Base,
    Channel,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    FlowDelivery,
    ManagedBot,
    Owner,
)

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="Isolated PostgreSQL required")


async def test_pressure_ignores_terminal_history_and_blocked_or_future_operations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert DATABASE_URL
    count = int(os.getenv("RESPONSE_HISTORY_ROWS", "1000"))
    assert 1000 <= count <= 2000000
    schema = "response_pressure_" + uuid.uuid4().hex
    engine = create_async_engine(DATABASE_URL, pool_size=1, max_overflow=0,
        connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(hello_capacity, "independent_session", sessions)
    measured: list[tuple[str, Any]] = []

    def capture(_conn: Any, _cursor: Any, sql: str, params: Any, _context: Any, _many: Any) -> None:
        if sql.startswith("SELECT EXISTS"):
            measured.append((sql, params))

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
            s.add_all([Channel(connection_enabled=True, id=1, bot_id=1, telegram_id=-1, title="synthetic"),
                Contact(id=1, bot_id=1, telegram_id=2), ContentFlow(id=1, bot_id=1, name="synthetic", kind="welcome")])
            await s.flush()
            s.add(ContentFlowVersion(id=1, flow_id=1, version=1, status="published", author_telegram_id=1))
            await s.flush()
            s.add_all([ContentStep(id=1, version_id=1, position=0, payload={}),
                FlowDelivery(id=1, bot_id=1, channel_id=1, contact_id=1, version_id=1, event_key="synthetic", status="completed")])
        async with sessions() as s, s.begin():
            await s.execute(text("INSERT INTO inbox_event(source_key,update_id,payload,status,attempts,available_at,last_error,received_at) SELECT 'interface',i,'{}','completed',1,now(),'',now()-interval '1 day' FROM generate_series(1,:n) i"), {"n": count})
            await s.execute(text("INSERT INTO delivery_operation(id,flow_delivery_id,step_id,position,operation_type,payload,media,status,attempts,due_at,error) SELECT i,1,1,i,'text','{}','[]','sent',1,now()-interval '1 day','' FROM generate_series(1,:n) i"), {"n": count * 18 // 10})
        async with engine.connect() as c:
            c = await c.execution_options(isolation_level="AUTOCOMMIT")
            for table in ("inbox_event", "delivery_operation"):
                await c.execute(text("VACUUM ANALYZE " + table))
        event.listen(engine.sync_engine, "before_cursor_execute", capture)
        started = time.monotonic()
        assert not await hello_capacity.hello_is_delayed()
        elapsed = time.monotonic() - started
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
        plans = []
        async with engine.connect() as c:
            for sql, params in measured:
                plan = (await c.exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, params)).scalar_one()[0]
                plans.append(plan["Execution Time"])
                def check(node: dict[str, Any]) -> None:
                    if count >= 100000 and node.get("Relation Name") in {"inbox_event", "delivery_operation"}:
                        assert node["Node Type"] != "Seq Scan"
                    for child in node.get("Plans", []):
                        check(child)
                check(plan["Plan"])
        assert elapsed < 2.5
        print({"history_inbox_rows": count, "history_operation_rows": count * 18 // 10,
               "pressure_ms": round(elapsed * 1000, 2), "plan_execution_ms": plans})
        child = count * 18 // 10 + 1
        async with sessions() as s, s.begin():
            await s.execute(text("UPDATE delivery_operation SET status='failed' WHERE id=1"))
            await s.execute(text("INSERT INTO delivery_operation(id,flow_delivery_id,step_id,position,operation_type,payload,media,status,attempts,due_at,error,depends_on_operation_id) VALUES (:id,1,1,:position,'text','{}','[]','scheduled',0,now()-interval '20 seconds','',1)"), {"id": child, "position": child})
        assert not await hello_capacity.hello_is_delayed()
        async with sessions() as s, s.begin():
            await s.execute(text("UPDATE delivery_operation SET status='sent' WHERE id=1"))
        assert await hello_capacity.hello_is_delayed()
        async with sessions() as s, s.begin():
            await s.execute(text("UPDATE delivery_operation SET due_at=now()+interval '180 days' WHERE id=:id"), {"id": child})
        assert not await hello_capacity.hello_is_delayed()
        async with sessions() as s, s.begin():
            await s.execute(text("UPDATE delivery_operation SET status='processing',lease_expires_at=now()-interval '20 seconds' WHERE id=:id"), {"id": child})
        assert await hello_capacity.hello_is_delayed()
        async with sessions() as s, s.begin():
            await s.execute(text("UPDATE delivery_operation SET lease_expires_at=now()-interval '1 second' WHERE id=:id"), {"id": child})
        assert not await hello_capacity.hello_is_delayed()
    finally:
        async with engine.begin() as c:
            await c.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
