from __future__ import annotations

import ast
import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import maintenance
from gramly_welcome.config import get_settings
from gramly_welcome.models import (
    Base,
    Channel,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    DeliveryJob,
    DeliveryOperation,
    DeliveryOperationHistoryDaily,
    FeatureFlag,
    FlowDelivery,
    FlowReceipt,
    InboxEvent,
    InboxReceipt,
    JobReceipt,
    JoinRequest,
    JoinRequestActivation,
    ManagedBot,
    Owner,
)
from gramly_welcome.retention_cleanup import archive_batch, prune_contacts, prune_terminal
from gramly_welcome.retention_stats import backfill_contact_registry, contacts_ever_query

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="Isolated PostgreSQL required")
KEY = "isolated-contact-registry-key-32-bytes-long"


@pytest.mark.parametrize("category", ["departure_event", "contact_ads"])
async def test_protected_windows_advance_and_rollback_atomically(
    store: Any, monkeypatch: pytest.MonkeyPatch, category: str,
) -> None:
    from gramly_welcome import retention_cleanup
    from gramly_welcome.models import AdCreative, AdImpression, DepartureEvent

    monkeypatch.setattr(retention_cleanup, "FLOW_SCAN_LIMIT", 1)
    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    async with store() as session, session.begin():
        session.add(FeatureFlag(key="history_cleanup", enabled=True, config={}))
        if category == "contact_ads":
            session.add(AdCreative(id=1, name="Isolated", text="Isolated", entities=[]))
            await session.flush()
            for n in (1, 2):
                session.add(AdImpression(id=n, public_token=uuid4(), creative_id=1, owner_id=1,
                                         bot_id=1, channel_id=1, contact_id=n, status="sent", selected_at=old))
        else:
            session.add(FlowDelivery(id=1, bot_id=1, channel_id=1, contact_id=1, version_id=1,
                                     event_key="protected-farewell-window", status="completed", created_at=old))
            await session.flush()
            for n in (1, 2):
                session.add(DepartureEvent(id=n, bot_id=1, owner_id=1, channel_id=1, contact_id=1,
                                           telegram_update_id=n, reason="left", occurred_at=old,
                                           farewell_delivery_id=1 if n == 1 else None))

    async def prune(session: Any, progress: dict[str, Any]) -> int:
        if category == "contact_ads":
            return await retention_cleanup.detach_contact_ads(session, now, progress=progress)
        return await prune_terminal(session, category, now, progress=progress)

    async with store() as session, session.begin():
        flag = await session.get(FeatureFlag, "history_cleanup", with_for_update=True)
        progress: dict[str, Any] = {}
        assert await prune(session, progress) == 0 and progress["after_id"] == 1
        flag.config = {"progress": progress}
    async with store() as session, session.begin():
        flag = await session.get(FeatureFlag, "history_cleanup", with_for_update=True)
        progress = dict(flag.config["progress"])
        assert await prune(session, progress) == 1
        flag.config = {"progress": progress}
        await session.rollback()
    async with store() as session, session.begin():
        flag = await session.get(FeatureFlag, "history_cleanup", with_for_update=True)
        assert flag.config["progress"]["after_id"] == 1
        progress = dict(flag.config["progress"])
        assert await prune(session, progress) == 1
        assert await prune(session, progress) == 0 and progress["passes"] == 1
        if category == "contact_ads":
            assert (await session.get(AdImpression, 1)).contact_id == 1
            assert (await session.get(AdImpression, 2)).contact_id is None
        else:
            assert await session.get(DepartureEvent, 1)
            assert await session.get(DepartureEvent, 2) is None


@pytest.fixture
async def store() -> AsyncIterator[Any]:
    assert DATABASE_URL
    schema = "retention_" + uuid4().hex
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add(Owner(id=1, telegram_id=1))
            await session.flush()
            session.add(
                ManagedBot(
                    id=1,
                    public_id=uuid4(),
                    owner_id=1,
                    telegram_id=10,
                    display_name="Isolated",
                    token_ciphertext="isolated",
                    path_secret="isolated",
                    webhook_secret="isolated",
                )
            )
            await session.flush()
            session.add_all(
                [
                    Channel(connection_enabled=True, is_active=True, id=1, bot_id=1, telegram_id=-1, title="Isolated"),
                    ContentFlow(id=1, bot_id=1, name="Welcome", kind="welcome"),
                    Contact(id=1, bot_id=1, telegram_id=20, bot_started=True),
                    Contact(
                        id=2, bot_id=1, telegram_id=21, first_seen_at=datetime.now(UTC) - timedelta(days=9),
                        last_seen_at=datetime.now(UTC) - timedelta(days=9)
                    ),
                ]
            )
            await session.flush()
            session.add(
                ContentFlowVersion(id=1, flow_id=1, version=1, status="published", author_telegram_id=1)
            )
            await session.flush()
            session.add(ContentStep(id=1, version_id=1, position=0, payload={}))
        yield sessions
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def test_leaf_dependencies_archive_atomic_and_live_chains_survive(store: Any) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    async with store() as session, session.begin():
        session.add_all(
            [
                FlowDelivery(
                    id=1,
                    bot_id=1,
                    channel_id=1,
                    contact_id=1,
                    version_id=1,
                    event_key="old",
                    status="completed",
                    created_at=old,
                    completed_at=old,
                ),
                FlowDelivery(
                    id=2,
                    bot_id=1,
                    channel_id=1,
                    contact_id=1,
                    version_id=1,
                    event_key="live",
                    status="processing",
                    created_at=old,
                ),
            ]
        )
        await session.flush()
        session.add(
            DeliveryOperation(
                id=1,
                flow_delivery_id=1,
                step_id=1,
                position=0,
                operation_type="text",
                status="sent",
                due_at=old,
                payload={"text": "private"},
            )
        )
        await session.flush()
        session.add_all(
            [
                DeliveryOperation(
                    id=2,
                    flow_delivery_id=1,
                    step_id=1,
                    position=1,
                    depends_on_operation_id=1,
                    operation_type="text",
                    status="cancelled",
                    error="join_request_window_expired",
                    due_at=old,
                ),
                DeliveryOperation(
                    id=3,
                    flow_delivery_id=2,
                    step_id=1,
                    position=0,
                    operation_type="text",
                    status="retry",
                    due_at=old,
                ),
            ]
        )
    async with store() as session, session.begin():
        assert await archive_batch(session, "operations", now, limit=2) == 2
    async with store() as session:
        assert set(await session.scalars(select(DeliveryOperation.id))) == {1, 3}
    async with store() as session, session.begin():
        assert await archive_batch(session, "operations", now, limit=2) == 2
    async with store() as session:
        async with session.begin():
            assert await archive_batch(session, "flows", now) == 1
            await session.rollback()
    async with store() as session:
        assert await session.get(FlowDelivery, 1)
        assert await session.scalar(select(func.count()).select_from(FlowReceipt)) == 0
    async with store() as session, session.begin():
        assert await archive_batch(session, "flows", now) == 1
        assert await archive_batch(session, "flows", now) == 0
    async with store() as session:
        assert await session.get(FlowDelivery, 2)
        assert await session.get(DeliveryOperation, 3)
        assert await session.scalar(select(func.sum(DeliveryOperationHistoryDaily.count))) == 2
        row = (
            await session.execute(text("SELECT count,expired_window_count,kind FROM delivery_history_daily"))
        ).one()
        assert row == (1, 1, "welcome")
        assert await session.get(FlowReceipt, (1, "old"))


async def test_archive_skips_busy_identity_and_receipt_replay(store: Any) -> None:
    now = datetime.now(UTC)
    async with store() as session, session.begin():
        session.add(
            InboxEvent(
                source_key="bot:1",
                update_id=123,
                payload={"private": True},
                status="completed",
                received_at=now - timedelta(days=9),
                processed_at=now - timedelta(days=9),
            )
        )
    async with store() as blocker, blocker.begin():
        await blocker.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('inbox:bot:1:123',0))"))
        async with asyncio.timeout(1), store() as session, session.begin():
            assert await archive_batch(session, "inbox", now) == 0
    async with store() as session, session.begin():
        assert await archive_batch(session, "inbox", now) == 1
        assert await session.get(InboxReceipt, ("bot:1", 123))
        assert await archive_batch(session, "inbox", now) == 0


async def test_inbox_bounded_full_delete_keeps_receipts_atomic_and_live_events(store: Any) -> None:
    from time import monotonic

    from gramly_welcome.retention_cleanup import INBOX

    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    async with store() as session, session.begin():
        await session.execute(text("""INSERT INTO inbox_event
          (id,source_key,update_id,payload,status,attempts,available_at,last_error,received_at,processed_at)
          SELECT n,'bot:1',n,jsonb_build_object('synthetic',repeat(md5(n::text),128)),
            CASE WHEN n<=400001 THEN 'processing' ELSE 'completed' END,0,:old,'',
            :old,CASE WHEN n=401004 THEN CAST(:now AS timestamptz) ELSE CAST(:old AS timestamptz) END
          FROM generate_series(1,401004)n"""), {'now': now, 'old': old})
        # A pre-existing longer receipt must not be shortened by compaction.
        session.add(InboxReceipt(source_key="bot:1", update_id=400002,
                                 expires_at=now + timedelta(days=190)))
        await session.execute(text("ANALYZE inbox_event"))
    async with asyncio.timeout(2.5), store() as session, session.begin():
        await _retention_limits(session)
        assert await archive_batch(session, "inbox", now) == 250
        assert await session.scalar(select(func.count()).select_from(InboxReceipt)) == 250
        await session.rollback()
    async with store() as session:
        assert await session.scalar(select(func.count()).select_from(InboxEvent)) == 401004
        assert await session.scalar(select(func.count()).select_from(InboxReceipt)) == 1
    for requested, expected in ((1000, 250), (500, 250), (73, 73)):
        async with asyncio.timeout(2.5), store() as session, session.begin():
            await _retention_limits(session)
            assert await archive_batch(session, "inbox", now, limit=requested) == expected
    async with store() as session:
        assert await session.scalar(select(func.count()).select_from(InboxReceipt)) == 573
        assert (await session.get(InboxReceipt, ("bot:1", 400002))).expires_at == now + timedelta(days=190)
        assert await session.scalar(select(func.count()).select_from(InboxEvent).where(
            InboxEvent.status == "processing")) == 400001
        assert await session.get(InboxEvent, 401004)  # Fresh completion is retained.

    candidate = INBOX.split("WITH candidates AS MATERIALIZED (", 1)[1].split("), removed AS", 1)[0]
    parameters = {"limit": 250, "cutoff": now - timedelta(days=7)}
    receipts = 573
    for expected in (250, 179, 0):
        async with asyncio.timeout(2.5), store() as session, session.begin():
            await _retention_limits(session)
            plan = (await session.scalar(text("EXPLAIN (FORMAT JSON) " + candidate), parameters))[0]
            assert any(node.get("Index Name") == "ix_inbox_completed_retention"
                       for node in _plan_nodes(plan["Plan"]))
            started = monotonic()
            assert await archive_batch(session, "inbox", now) == expected
            elapsed = monotonic() - started
            assert elapsed < 2
            assert await session.scalar(select(func.count()).select_from(InboxReceipt)) == receipts + expected
            await session.rollback()
        async with store() as session:
            assert await session.scalar(select(func.count()).select_from(InboxReceipt)) == receipts
        async with asyncio.timeout(2.5), store() as session, session.begin():
            await _retention_limits(session)
            assert await archive_batch(session, "inbox", now) == expected
        receipts += expected
        print(f"inbox_sparse_full_dml_rows={expected} seconds={elapsed:.4f}")
    async with store() as session:
        assert await session.scalar(select(func.count()).select_from(InboxReceipt)) == 1002
        assert (await session.get(InboxReceipt, ("bot:1", 400002))).expires_at == now + timedelta(days=190)
        assert await session.scalar(select(func.count()).select_from(InboxEvent).where(
            InboxEvent.status == "processing")) == 400001
        assert await session.get(InboxEvent, 401004)


async def test_flow_batch_uses_weighted_1000_budget_and_rolls_back_all_counts(
    store: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from time import monotonic

    from gramly_welcome.models import DeliveryHistoryDaily

    assert DATABASE_URL
    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    async with store() as session, session.begin():
        session.add_all([
            FlowDelivery(id=n, bot_id=1, channel_id=1, contact_id=1, version_id=1,
                         event_key=f"weighted-{n}", status="completed", created_at=old, completed_at=old)
            for n in range(1, 1202)
        ])
        await session.flush()
        await session.execute(text("UPDATE flow_delivery SET completed_at=:older WHERE id=1200"),
                              {"older": old - timedelta(days=1)})
        session.add_all([
            JoinRequest(id=n, bot_id=1, channel_id=1, contact_id=1, telegram_update_id=n,
                        welcome_delivery_id=n, status="approved", created_at=old, processed_at=old)
            for n in range(1, 1201)
        ])
        session.add(DeliveryOperation(id=1, flow_delivery_id=1201, step_id=1, position=0,
                                     operation_type="message", status="scheduled", due_at=now))
    async with store() as session:
        schema = await session.scalar(text("SELECT current_schema()"))
    scoped = create_async_engine(DATABASE_URL, pool_size=1, max_overflow=0,
                                 connect_args={"server_settings": {"search_path": schema}})
    settings = get_settings().model_copy(update={"database_url": DATABASE_URL,
                                                            "owner_database_url": None})
    monkeypatch.setattr(maintenance, "build_engine", lambda _: scoped)
    monkeypatch.setattr(maintenance, "get_settings", lambda: settings)
    timings: list[float] = []

    async def work() -> None:
        # Both trial and committed batches use the real scoped connect hook.
        for requested, physical in ((1000, 200), (500, 200), (73, 72)):
            async with asyncio.timeout(2.5), maintenance.sessions() as session, session.begin():
                await session.execute(text("SET LOCAL statement_timeout='2s'"))
                await session.execute(text("SET LOCAL plan_cache_mode=force_generic_plan"))
                await session.execute(text("SET LOCAL lock_timeout='1s'"))
                started = monotonic()
                assert await archive_batch(session, "flows", now, limit=requested) == physical
                timings.append(monotonic() - started)
                assert await session.scalar(text(
                    "SELECT count(*) FROM pg_prepared_statements WHERE generic_plans>0 "
                    "AND strpos(statement,'WITH scanned AS MATERIALIZED') BETWEEN 1 AND 3 "
                    "AND statement LIKE '%DELETE FROM flow_delivery f USING bounded%' "
                    "AND statement LIKE '%LIMIT " + str(min(requested, 100)) + " FOR UPDATE OF f SKIP LOCKED%'"
                ))
                await session.rollback()
        async with maintenance.sessions() as session:
            assert await session.scalar(select(func.count()).select_from(FlowDelivery)) == 1201
            assert await session.scalar(select(func.count()).select_from(FlowReceipt)) == 0
            assert await session.scalar(select(func.coalesce(func.sum(DeliveryHistoryDaily.count), 0))) == 0
            assert await session.scalar(select(func.count()).select_from(JoinRequest)
                                        .where(JoinRequest.welcome_delivery_id.is_(None))) == 0
        async with asyncio.timeout(2.5), maintenance.sessions() as session, session.begin():
            await session.execute(text("SET LOCAL statement_timeout='2s'"))
            await session.execute(text("SET LOCAL lock_timeout='1s'"))
            started = monotonic()
            assert await archive_batch(session, "flows", now, limit=1000) == 200
            timings.append(monotonic() - started)
        async with maintenance.sessions() as session:
            assert await session.scalar(select(func.count()).select_from(FlowDelivery)) == 1101
            assert await session.scalar(select(func.count()).select_from(FlowReceipt)) == 100
            assert await session.scalar(select(func.sum(DeliveryHistoryDaily.count))) == 100
            assert await session.scalar(select(func.count()).select_from(JoinRequest)) == 1200
            assert await session.scalar(select(func.count()).select_from(JoinRequest)
                                        .where(JoinRequest.welcome_delivery_id.is_(None))) == 100
            assert await session.get(FlowDelivery, 1201)  # Its live operation prevents pruning.
            assert await session.get(FlowDelivery, 1200) is None  # Oldest completion wins over id.
            assert await session.get(FlowDelivery, 250)
            assert await session.get(DeliveryOperation, 1)

    monkeypatch.setattr(maintenance, "maintain", work)
    await maintenance.bounded_run()
    print({"synthetic_old_flows": 1200, "flow_deletes": 100, "child_pointer_updates": 100,
           "physical_budget": 1000, "batch_seconds": timings})


async def test_contact_registry_count_survives_pruning_and_private_contacts_stay(store: Any) -> None:
    now = datetime.now(UTC)
    async with store() as session, session.begin():
        assert await backfill_contact_registry(session, KEY) == 2
        assert await backfill_contact_registry(session, KEY) == 0
        assert await session.scalar(select(contacts_ever_query())) == 2
        assert await prune_contacts(session, now, KEY) == 1
        assert await session.scalar(select(contacts_ever_query())) == 2
    async with store() as session:
        assert await session.get(Contact, 1)
        assert await session.get(Contact, 2) is None


async def test_disabled_cleanup_keeps_history_and_persists_fair_daily_checkpoint(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    now = datetime.now(UTC)
    async with store() as session, session.begin():
        session.add(FeatureFlag(key="history_cleanup", enabled=False, config={}))
        session.add(
            InboxEvent(
                source_key="bot:1",
                update_id=500,
                payload={"isolated": True},
                status="completed",
                received_at=now - timedelta(days=9),
            )
        )
        session.add(
            FlowDelivery(
                id=1,
                bot_id=1,
                channel_id=1,
                contact_id=1,
                version_id=1,
                event_key="kept",
                status="completed",
                created_at=now - timedelta(days=9),
            )
        )
    monkeypatch.setattr(maintenance, "independent_session", store)
    monkeypatch.setattr(maintenance, "get_settings", lambda: SimpleNamespace(contact_registry_hmac_key=""))
    media_cleanup = AsyncMock(return_value=0)
    monkeypatch.setattr(maintenance, "cleanup_media", media_cleanup, raising=False)
    monkeypatch.setattr(maintenance, "ObjectStorage", lambda _settings: None, raising=False)
    monkeypatch.setattr(maintenance, "ensure_weekly_snapshot", AsyncMock())
    await maintenance.maintain()
    media_cleanup.assert_not_awaited()
    async with store() as session:
        assert await session.get(FlowDelivery, 1)
        assert await session.scalar(select(func.count()).select_from(InboxEvent)) == 1
        flag = await session.get(FeatureFlag, "history_cleanup")
        assert flag and not flag.enabled and not flag.config["last_guard_safe"]
        assert flag.config["daily"] and "cursor" in flag.config


async def test_five_bounded_batches_on_fifteen_thousand_operations(store: Any) -> None:
    import json
    from time import monotonic

    now = datetime.now(UTC)
    async with store() as session, session.begin():
        await session.execute(
            text("""INSERT INTO flow_delivery(id,bot_id,channel_id,contact_id,version_id,event_key,status,created_at,completed_at,retention_expired_window)
        SELECT n+100,1,1,1,1,'isolated-load:'||n,'completed',:old,:old,false FROM generate_series(1,5000) n"""),
            {"old": now - timedelta(days=9)},
        )
        await session.execute(
            text("""INSERT INTO delivery_operation(id,flow_delivery_id,step_id,position,operation_type,payload,media,status,attempts,due_at,error,created_at,depends_on_operation_id)
        SELECT 100000+n*3+p,n+100,1,p,'text','{}','[]','sent',1,:old,'',:old,
        CASE WHEN p>0 THEN 100000+n*3+p-1 ELSE NULL END
        FROM generate_series(1,5000) n CROSS JOIN generate_series(0,2) p"""),
            {"old": now - timedelta(days=9)},
        )
        await session.execute(text("ANALYZE flow_delivery"))
        await session.execute(text("ANALYZE delivery_operation"))
    durations = []
    removed = 0
    progress: dict[str, Any] = {}
    for _ in range(5):
        started = monotonic()
        async with asyncio.timeout(2.5), store() as session, session.begin():
            await session.execute(text("SET LOCAL statement_timeout='2s'"))
            removed += await archive_batch(session, "operations", now, progress=progress) // 2
        durations.append(monotonic() - started)
    assert removed == 1250
    async with store() as session:
        plan = await session.scalar(
            text("EXPLAIN (FORMAT JSON) SELECT id FROM delivery_operation WHERE flow_delivery_id=101")
        )
        names = []

        def visit(node: dict[str, Any]) -> None:
            if node.get("Index Name"):
                names.append(node["Index Name"])
            for child in node.get("Plans", []):
                visit(child)

        visit(plan[0]["Plan"])
        assert "ix_delivery_operation_flow_delivery_id" in names
    print(
        json.dumps(
            {
                "isolated": True,
                "initial_operations": 15000,
                "removed_operations": removed,
                "batch_seconds": [round(value, 3) for value in durations],
                "five_minute_capacity_ops_per_second": round(removed / 300, 3),
                "indexes": names,
            }
        )
    )


async def test_terminal_dependencies_release_only_obsolete_contacts(store: Any) -> None:
    from gramly_welcome.models import (
        AdCreative,
        AdImpression,
        JoinRequest,
        JoinRequestActivation,
        LegacyHistoryDaily,
    )
    from gramly_welcome.retention_cleanup import TERMINAL_REFERENCES, detach_contact_ads, prune_terminal

    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    async with store() as session, session.begin():
        session.add_all(
            [
                JoinRequest(
                    id=1,
                    bot_id=1,
                    channel_id=1,
                    contact_id=2,
                    telegram_update_id=101,
                    status="approved",
                    created_at=old,
                    processed_at=old,
                ),
                JoinRequest(
                    id=2,
                    bot_id=1,
                    channel_id=1,
                    contact_id=1,
                    telegram_update_id=102,
                    status="pending",
                    created_at=old,
                ),
            ]
        )
        await session.flush()
        session.add(
            JoinRequestActivation(
                id=1,
                public_id=uuid4(),
                join_request_id=1,
                bot_id=1,
                contact_id=2,
                token_digest="isolated",
                status="granted",
                due_at=old,
                expires_at=old,
                granted_at=old,
                created_at=old,
            )
        )
        session.add(AdCreative(id=1, name="Isolated", text="Isolated", entities=[]))
        await session.flush()
        session.add(
            AdImpression(
                id=1,
                public_token=uuid4(),
                creative_id=1,
                owner_id=1,
                bot_id=1,
                channel_id=1,
                contact_id=2,
                flow_delivery_id=None,
                status="sent",
                selected_at=old,
                shown_at=old,
                links=[],
            )
        )
    async with store() as session, session.begin():
        assert await prune_terminal(session, "join_request", now) == 0
        assert await prune_terminal(session, "join_request_activation", now) == 1
        assert await prune_terminal(session, "join_request", now) == 1
        for category in TERMINAL_REFERENCES:
            assert await prune_terminal(session, category, now) == 0
        assert await detach_contact_ads(session, now) == 1
        assert await backfill_contact_registry(session, KEY) == 2
        assert await backfill_contact_registry(session, KEY) == 0
        assert await prune_contacts(session, now, KEY) == 1
    async with store() as session:
        assert await session.get(Contact, 1)
        assert await session.get(Contact, 2) is None
        assert await session.get(JoinRequest, 2)
        ad = await session.get(AdImpression, 1)
        assert ad and ad.contact_id is None and ad.status == "sent"
        assert await session.scalar(select(func.sum(LegacyHistoryDaily.count))) == 1


async def test_legacy_greeting_compaction_is_atomic_and_keeps_event_receipt(store: Any) -> None:
    from gramly_welcome.models import GreetingDelivery, LegacyHistoryDaily
    from gramly_welcome.retention_cleanup import prune_terminal

    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    async with store() as session, session.begin():
        session.add(
            GreetingDelivery(
                id=1,
                bot_id=1,
                channel_id=1,
                contact_id=1,
                event_key="legacy:123",
                status="sent",
                due_at=old,
                sent_at=old,
                created_at=old,
            )
        )
    async with store() as session, session.begin():
        assert await prune_terminal(session, "greeting_delivery", now) == 1
        await session.rollback()
    async with store() as session:
        assert await session.get(GreetingDelivery, 1)
        assert await session.get(FlowReceipt, (1, "legacy:123")) is None
        assert await session.scalar(select(func.count()).select_from(LegacyHistoryDaily)) == 0
    async with store() as session, session.begin():
        assert await prune_terminal(session, "greeting_delivery", now) == 1
        assert await prune_terminal(session, "greeting_delivery", now) == 0
        assert await session.get(FlowReceipt, (1, "legacy:123"))
        assert await session.scalar(select(func.sum(LegacyHistoryDaily.count))) == 1


async def test_partitioned_job_history_ctid_is_bounded_by_partition(store: Any) -> None:
    from gramly_welcome.models import JobReceipt

    now = datetime.now(UTC)
    async with store() as session, session.begin():
        await session.execute(
            text("""CREATE TABLE delivery_job_history (
          id bigint NOT NULL, source_kind text NOT NULL, source_id bigint NOT NULL,
          status text NOT NULL, finished_at timestamptz NOT NULL
        ) PARTITION BY RANGE(finished_at)""")
        )
        for name, start, end in (("older", "2020-01-01", "2021-01-01"), ("old", "2021-01-01", "2022-01-01")):
            await session.execute(
                text(
                    f"CREATE TABLE history_{name} PARTITION OF delivery_job_history FOR VALUES FROM ('{start}') TO ('{end}')"
                )
            )
        await session.execute(
            text("""INSERT INTO delivery_job_history VALUES
          (1,'delivery_operation',100,'completed','2020-01-01'),
          (2,'delivery_operation',101,'completed','2021-01-01')""")
        )
        # Both partition-local ctids are (0,1); only one row may be deleted.
        assert await archive_batch(session, "job_history", now, limit=1) == 1
        assert await session.scalar(text("SELECT count(*) FROM delivery_job_history")) == 1
        assert await session.get(JobReceipt, "delivery_operation:100")
        assert await session.get(JobReceipt, "delivery_operation:101") is None
        assert await archive_batch(session, "job_history", now, limit=1) == 1
        assert await session.get(JobReceipt, "delivery_operation:101")


def _join_scheduler_function() -> str:
    migration = ast.parse((Path(__file__).parents[1] / "alembic/versions/0032_delivery_jobs.py").read_text())
    trigger = next(node.value for node in ast.walk(migration)
                   if isinstance(node, ast.Constant) and isinstance(node.value, str)
                   and "CREATE FUNCTION gramly_sync_delivery_job()" in node.value)
    # Exercise the released DELETE branch, including its indexed terminal guard
    # and advisory lock. No test-only timing delays stand in for trigger work.
    trigger = trigger.replace("source_kind=TG_TABLE_NAME AND source_id=OLD.id",
        'source_kind=TG_TABLE_NAME::text COLLATE "default" AND source_id=OLD.id '
        "AND status NOT IN ('completed','failed','cancelled')")
    trigger = trigger.replace("IF TG_OP = 'DELETE' THEN",
        "PERFORM pg_advisory_xact_lock(hashtextextended('job:' || TG_TABLE_NAME::text || ':' || "
        "CASE WHEN TG_OP='DELETE' THEN OLD.id ELSE NEW.id END::text,0)); IF TG_OP = 'DELETE' THEN")
    return trigger


async def test_join_batches_keep_trigger_budget_lower_limits_and_atomic_history(store: Any) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    trigger = _join_scheduler_function()
    async with store() as session, session.begin():
        await session.execute(text("""INSERT INTO join_request
          (id,bot_id,channel_id,contact_id,telegram_update_id,status,delay_snapshot_seconds,
           attempts,error,created_at,processed_at)
          SELECT n,1,1,1,n,'approved',0,0,'',:old,:old FROM generate_series(1,4000)n"""), {"old": old})
        await session.execute(text("""INSERT INTO delivery_job
          (id,source_kind,source_id,lane,priority,status,due_at,next_attempt_at,
           attempts,dedupe_key,error_code,created_at,updated_at)
          SELECT n,CASE WHEN n<=4000 THEN 'join_request' ELSE 'synthetic_other' END,n,
          'standard',100,CASE WHEN n=1 THEN 'processing' ELSE 'completed' END,
          :old,:old,0,'synthetic-'||n,'',:old,:old FROM generate_series(1,10000)n"""), {"old": old})
        session.add(JoinRequestActivation(id=1, public_id=uuid4(), join_request_id=2,
            bot_id=1, contact_id=1, token_digest="synthetic", status="pending", due_at=old, expires_at=old))
        await session.flush()
        await session.execute(text("UPDATE join_request SET status='pending' WHERE id=3"))
        await session.execute(text("UPDATE join_request SET processed_at=:now WHERE id=4"), {"now": now})
        await session.execute(text("""UPDATE join_request SET status='failed',error=
          (ARRAY['telegram_temporary_error','internal_error','uncertain','sending_uncertain'])[id-4]
          WHERE id BETWEEN 5 AND 8"""))
        await session.execute(text(trigger))
        await session.execute(text("CREATE TRIGGER trg_join_request_deleted_job AFTER DELETE ON join_request "
                                   "FOR EACH ROW EXECUTE FUNCTION gramly_sync_delivery_job()"))
        for table in ("join_request", "join_request_activation", "delivery_job"):
            await session.execute(text("ANALYZE " + table))

    async def configure(session: Any) -> None:
        await session.execute(text("SET LOCAL statement_timeout='2s'"))
        await session.execute(text("SET LOCAL lock_timeout='1s'"))
        for option in ("jit", "enable_hashjoin", "enable_mergejoin", "enable_material"):
            await session.execute(text("SET LOCAL " + option + "=off"))

    for requested, expected in ((1000, 250), (500, 250), (73, 73)):
        async with asyncio.timeout(2.5), store() as session, session.begin():
            await configure(session)
            assert await prune_terminal(session, "join_request", now, limit=requested) == expected
            assert await session.scalar(text("SELECT sum(count) FROM legacy_history_daily")) == expected
            await session.rollback()
        async with store() as session:
            assert await session.scalar(text("SELECT count(*) FROM join_request")) == 4000
            assert await session.scalar(text("SELECT count(*) FROM legacy_history_daily")) == 0

    # The existing five-round ceiling remains five bounded units, not a retry loop.
    for _ in range(5):
        async with asyncio.timeout(2.5), store() as session, session.begin():
            await configure(session)
            assert await prune_terminal(session, "join_request", now) == 250
    async with store() as session:
        assert await session.scalar(text("SELECT count(*) FROM join_request")) == 2750
        assert await session.scalar(text("SELECT sum(count) FROM legacy_history_daily")) == 1250
        assert await session.scalar(text("SELECT count(*) FROM join_request WHERE id<=8")) == 8
        assert await session.get(JoinRequestActivation, 1)
        assert await session.scalar(text("SELECT count(*) FROM delivery_job")) == 10000
        assert await session.scalar(text("SELECT count(*) FROM delivery_job WHERE updated_at<>:old"), {"old": old}) == 0


async def _retention_limits(session: Any) -> None:
    await session.execute(text("SET LOCAL statement_timeout='2s'"))
    await session.execute(text("SET LOCAL lock_timeout='1s'"))
    for option in ("jit", "enable_hashjoin", "enable_mergejoin", "enable_material"):
        await session.execute(text("SET LOCAL " + option + "=off"))


def _plan_nodes(node: dict[str, Any]) -> list[dict[str, Any]]:
    return [node] + [item for child in node.get("Plans", []) for item in _plan_nodes(child)]


async def test_sparse_terminal_join_index_avoids_protected_prefix_and_preserves_trigger_history(store: Any) -> None:
    import importlib.util

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    async with store() as session, session.begin():
        session.add(FlowDelivery(id=1, bot_id=1, channel_id=1, contact_id=1, version_id=1,
                                 event_key="protected", status="processing"))
        await session.flush()
        await session.execute(text("DROP INDEX ix_join_request_terminal_retention"))
        await session.execute(text("""INSERT INTO join_request
          (id,bot_id,channel_id,contact_id,telegram_update_id,welcome_delivery_id,status,
           delay_snapshot_seconds,attempts,error,created_at,processed_at)
          SELECT n,1,1,1,n,CASE WHEN n<=375000 THEN 1 ELSE NULL END,
           (ARRAY['approved','joined','failed'])[1+n%3],0,0,'',
           CASE WHEN n BETWEEN 375001 AND 415000 THEN CAST(:now AS timestamptz) ELSE CAST(:old AS timestamptz) END,
           CASE WHEN n BETWEEN 375001 AND 415000 THEN CAST(:now AS timestamptz) ELSE CAST(:old AS timestamptz) END
          FROM generate_series(1,415067)n"""), {"now": now, "old": old})
        await session.execute(text("""UPDATE join_request SET error=
          (ARRAY['telegram_temporary_error','internal_error','uncertain','sending_uncertain'])[id-415060]
          WHERE id BETWEEN 415061 AND 415064"""))
        await session.execute(text("UPDATE join_request SET processed_at=:now WHERE id=415067"), {"now": now})
        session.add(JoinRequestActivation(id=1, public_id=uuid4(), join_request_id=415065,
            bot_id=1, contact_id=1, token_digest="synthetic", status="expired", due_at=old, expires_at=old))
        await session.execute(text("""INSERT INTO delivery_job
          (id,source_kind,source_id,lane,priority,status,due_at,next_attempt_at,
           attempts,dedupe_key,error_code,created_at,updated_at)
          SELECT n,'join_request',n,'standard',100,
           CASE WHEN n=415066 THEN 'processing' ELSE 'completed' END,
           :old,:old,0,'synthetic-'||n,'',:old,:old FROM generate_series(1,415067)n"""), {"old": old})
        await session.execute(text(_join_scheduler_function()))
        await session.execute(text("CREATE TRIGGER trg_join_request_deleted_job AFTER DELETE ON join_request "
                                   "FOR EACH ROW EXECUTE FUNCTION gramly_sync_delivery_job()"))
        for table in ("join_request", "join_request_activation", "delivery_job"):
            await session.execute(text("ANALYZE " + table))

    class Recorder:
        statement: Any
        parameters: Any

        async def scalar(self, statement: Any, parameters: Any) -> int:
            self.statement, self.parameters = statement, parameters
            return 0

    recorder: Any = Recorder()
    await prune_terminal(recorder, "join_request", now)
    candidate = str(recorder.statement).split("WITH candidates AS MATERIALIZED (", 1)[1].split("), removed AS", 1)[0]
    async with asyncio.timeout(2.5), store() as session, session.begin():
        await _retention_limits(session)
        before = (await session.scalar(text("EXPLAIN (ANALYZE,TIMING OFF,FORMAT JSON) " + candidate),
                                       recorder.parameters))[0]
        assert sum(node.get("Rows Removed by Filter", 0) for node in _plan_nodes(before["Plan"])
                   if node.get("Relation Name") == "join_request") >= 400000
        assert await prune_terminal(session, "join_request", now) == 60
        assert await session.scalar(text("SELECT sum(count) FROM legacy_history_daily")) == 60
        await session.rollback()

    path = Path(__file__).parents[1] / "alembic/versions/0052_join_retention_index.py"
    spec = importlib.util.spec_from_file_location("join_retention_migration", path)
    assert spec and spec.loader
    migration: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    def upgrade(connection: Any) -> None:
        context = MigrationContext.configure(connection)
        migration.op = Operations(context)
        with context.begin_transaction():
            migration.upgrade()

    async with store.kw["bind"].connect() as connection:
        await connection.run_sync(upgrade)

    async with asyncio.timeout(2.5), store() as session, session.begin():
        await _retention_limits(session)
        improved = (await session.scalar(text("EXPLAIN (ANALYZE,TIMING OFF,FORMAT JSON) " + candidate),
                                         recorder.parameters))[0]
        assert any(node.get("Index Name") == migration.INDEX for node in _plan_nodes(improved["Plan"]))
        assert await prune_terminal(session, "join_request", now) == 60
        assert await session.scalar(text("SELECT sum(count) FROM legacy_history_daily")) == 60
        assert await session.scalar(text("SELECT count(*) FROM join_request WHERE id>=415061")) == 7
        assert await session.scalar(text("SELECT count(*) FROM join_request WHERE welcome_delivery_id IS NOT NULL")) == 375000
        assert await session.scalar(text("SELECT count(*) FROM delivery_job WHERE updated_at<>:old"), {"old": old}) == 0
        await session.rollback()
    async with store() as session:
        assert await session.scalar(text("SELECT count(*) FROM join_request")) == 415067
        assert await session.scalar(text("SELECT count(*) FROM legacy_history_daily")) == 0
    print(f"join_sparse_before_ms={before['Execution Time']:.3f} after_ms={improved['Execution Time']:.3f}")


async def test_sparse_flow_fence_preserves_weighted_fk_budget_and_atomic_receipts(store: Any) -> None:
    from gramly_welcome.retention_cleanup import FLOWS

    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    async with store() as session, session.begin():
        await session.execute(text("""INSERT INTO flow_delivery
          (id,bot_id,channel_id,contact_id,version_id,event_key,status,created_at,completed_at)
          SELECT n,1,1,1,1,'synthetic-'||n,CASE WHEN n=100001 THEN 'processing' ELSE 'completed' END,
           :old,:old FROM generate_series(1,100001)n"""), {"old": old})
        await session.execute(text("""INSERT INTO delivery_operation
          (id,flow_delivery_id,step_id,position,operation_type,payload,media,status,attempts,due_at,error)
          SELECT n,1+(n-1)/4,1,(n-1)%4,'sendMessage','{}','[]','sent',0,:old,''
          FROM generate_series(1,228000)n"""), {"old": old})
        await session.execute(text("""INSERT INTO join_request
          (id,bot_id,channel_id,contact_id,telegram_update_id,welcome_delivery_id,status,
           delay_snapshot_seconds,attempts,error,created_at,processed_at)
          SELECT n,1,1,1,n,57000+n,'approved',0,0,'',:old,:old FROM generate_series(1,500)n"""), {"old": old})
        await session.execute(text("""INSERT INTO join_request_activation
          (id,public_id,join_request_id,bot_id,contact_id,token_digest,status,due_at,expires_at,
           delivery_id,attempts,error)
          SELECT n,gen_random_uuid(),n,1,1,'synthetic-'||n,'expired',:old,:old,57000+n,0,''
          FROM generate_series(1,100)n"""), {"old": old})
        await session.execute(text("""INSERT INTO ad_creative
          (id,name,text,entities,cta_text,cta_url,weight,is_active) VALUES(1,'Synthetic','','[]','','',1,false)"""))
        await session.execute(text("""INSERT INTO ad_impression
          (id,public_token,creative_id,owner_id,bot_id,channel_id,contact_id,flow_delivery_id,
           status,destination_url,click_count,error)
          SELECT n,gen_random_uuid(),1,1,1,1,1,57000+n,'sent','',0,'' FROM generate_series(1,50)n"""))
        await session.execute(text("""INSERT INTO departure_event
          (id,bot_id,owner_id,channel_id,contact_id,telegram_update_id,reason,farewell_delivery_id)
          SELECT n,1,1,1,1,n,'left',57000+n FROM generate_series(1,25)n"""))
        await session.execute(text(_join_scheduler_function()))
        # Released scheduler UPDATE triggers deliberately do not fire on the
        # retention FK pointer-only SET NULL updates.
        await session.execute(text("CREATE TRIGGER trg_join_request_updated_job AFTER UPDATE OF status,due_at "
                                   "ON join_request FOR EACH ROW EXECUTE FUNCTION gramly_sync_delivery_job()"))
        for table in ("delivery_operation", "greeting_delivery", "join_request_activation",
                      "client_message", "broadcast_recipient", "rotation_recommendation"):
            await session.execute(text(f"CREATE TRIGGER trg_{table}_delivery_job "
                                       f"AFTER INSERT OR UPDATE OF status,due_at OR DELETE ON {table} "
                                       "FOR EACH ROW EXECUTE FUNCTION gramly_sync_delivery_job()"))
        for table in ("flow_delivery", "delivery_operation", "join_request", "join_request_activation",
                      "ad_impression", "departure_event"):
            await session.execute(text("ANALYZE " + table))
    async with store.kw["bind"].connect() as connection:
        await connection.execution_options(isolation_level="AUTOCOMMIT")
        await connection.execute(text("VACUUM ANALYZE delivery_operation"))

    original = FLOWS.replace("o.flow_delivery_id=f.id OFFSET 0", "o.flow_delivery_id=f.id")
    fenced = original.replace("o.flow_delivery_id=f.id)", "o.flow_delivery_id=f.id OFFSET 0)", 1)
    assert FLOWS == fenced
    parameters = {"cutoff": now-timedelta(days=7), "expires": now+timedelta(days=180), "limit": 1000, "budget": 1000,
                  "after_at": old, "after_id": 57000, "scan_limit": 500}
    for label, sql in (("original", original), ("fenced", fenced)):
        async with asyncio.timeout(2.5), store() as session, session.begin():
            await _retention_limits(session)
            plan = (await session.scalar(text("EXPLAIN (ANALYZE,TIMING OFF,FORMAT JSON) " + sql), parameters))[0]
            if label == "fenced":
                assert any(node.get("Relation Name") == "delivery_operation" and node["Node Type"] == "Index Only Scan"
                           for node in _plan_nodes(plan["Plan"]))
            assert await session.scalar(text("SELECT sum(count) FROM delivery_history_daily")) == 412
            assert await session.scalar(text("SELECT count(*) FROM flow_receipt")) == 412
            for table, column, expected in (("join_request", "welcome_delivery_id", 412),
                                             ("join_request_activation", "delivery_id", 100),
                                             ("ad_impression", "flow_delivery_id", 50),
                                             ("departure_event", "farewell_delivery_id", 25)):
                assert await session.scalar(text(f"SELECT count(*) FROM {table} WHERE {column} IS NULL")) == expected
            assert await session.scalar(text("SELECT count(*) FROM delivery_job")) == 0
            await session.rollback()
        print(f"flow_{label}_full_dml_ms={plan['Execution Time']:.3f}")
    async with asyncio.timeout(2.5), store() as session, session.begin():
        await _retention_limits(session)
        assert await session.scalar(text(fenced), parameters) == 999
        await session.rollback()
    async with store() as session:
        assert await session.scalar(text("SELECT count(*) FROM flow_delivery")) == 100001
        assert await session.scalar(text("SELECT count(*) FROM delivery_operation")) == 228000
        assert await session.scalar(text("SELECT count(*) FROM join_request WHERE welcome_delivery_id IS NULL")) == 0
        assert await session.scalar(text("SELECT count(*) FROM flow_receipt")) == 0
        assert await session.scalar(text("SELECT count(*) FROM delivery_history_daily")) == 0


async def test_contact_membership_fence_preserves_all_refs_registry_and_personal_rights(
    store: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    now = datetime.now(UTC)
    async with store() as session, session.begin():
        await session.execute(text("""CREATE INDEX ix_contact_transient_retention ON contact(last_seen_at,id)
          WHERE NOT bot_started AND personal_dialog_started_at IS NULL AND consent_status='none'
          AND consented_at IS NULL AND unsubscribed_at IS NULL"""))
        await session.execute(text("UPDATE contact SET personal_dialog_started_at=:now WHERE id=2"), {"now": now})
        await session.execute(text("""INSERT INTO contact
          (id,bot_id,telegram_id,username,first_name,last_name,language_code,gender,delivery_status,
           bot_started,consent_status,consent_version,consent_source,last_seen_at,last_error)
          SELECT n,1,1000000+n,'','','','unknown','unknown','unknown',false,'none','','',
           :old,'' FROM generate_series(10,400009)n"""), {"old": now-timedelta(days=9)})
        await session.execute(text("""INSERT INTO channel_membership
          (id,channel_id,contact_id,status,last_update_id,joined_at)
          SELECT n,1,n,'active',n,:old FROM generate_series(1010,400009)n"""), {"old": now-timedelta(days=9)})
        await session.execute(text("UPDATE contact SET bot_started=true WHERE id=10"))
        await session.execute(text("UPDATE contact SET personal_dialog_started_at=:now WHERE id=11"), {"now": now})
        await session.execute(text("UPDATE contact SET unsubscribed_at=:now,delivery_status='blocked' WHERE id=12"), {"now": now})
        await session.execute(text("UPDATE contact SET consent_status='active',consented_at=:now WHERE id=13"), {"now": now})
        await session.execute(text("""INSERT INTO flow_delivery
          (id,bot_id,channel_id,contact_id,version_id,event_key,status,created_at,completed_at)
          SELECT n,1,1,n,1,'protected-'||n,'completed',:old,:old
          FROM generate_series(20,519)n"""), {"old": now-timedelta(days=9)})
        await session.execute(text("""INSERT INTO join_request
          (id,bot_id,channel_id,contact_id,telegram_update_id,status,
           delay_snapshot_seconds,attempts,error,created_at,processed_at)
          SELECT n,1,1,n,n,'approved',0,0,'',:old,:old
          FROM generate_series(520,619)n"""), {"old": now-timedelta(days=9)})
        await session.execute(text("""INSERT INTO departure_event
          (id,bot_id,owner_id,channel_id,contact_id,telegram_update_id,reason,occurred_at)
          SELECT n,1,1,1,n,n,'left',:old FROM generate_series(620,719)n"""),
          {"old": now-timedelta(days=9)})
        await session.execute(text("UPDATE contact SET first_seen_at=least(first_seen_at,last_seen_at)"))
        for table in ("contact", "channel_membership", "flow_delivery", "join_request", "departure_event"):
            await session.execute(text("ANALYZE " + table))
    async with store.kw["bind"].connect() as connection:
        await connection.execution_options(isolation_level="AUTOCOMMIT")
        await connection.execute(text("VACUUM ANALYZE channel_membership"))

    statements: list[Any] = []
    scans: list[Any] = []
    execute: Any = AsyncSession.execute

    async def measured(session: Any, statement: Any, *args: Any, **kwargs: Any) -> Any:
        if "FROM contact JOIN managed_bot" in str(statement):
            statements.append(statement)
        elif str(statement).startswith("SELECT contact.id, contact.last_seen_at"):
            scans.append(statement)
        return await execute(session, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", measured)
    # A protected prefix can fill the scan window; a later window still reaches the delete cap.
    for after_id in (0, 719):
        for requested in (1000, 500, 73, 13):
            expected = 6 if after_id == 0 else min(requested, 50)
            async with asyncio.timeout(2.5), store() as session, session.begin():
                await _retention_limits(session)
                progress = {"after_id": after_id, "after_at": (now-timedelta(days=9)).isoformat()} if after_id else {}
                assert await prune_contacts(session, now, KEY, limit=requested, progress=progress) == expected
                assert await session.scalar(text("SELECT sum(registered) FROM contact_registry_counter")) == expected
                assert await session.scalar(text("SELECT count(*) FROM contact WHERE id BETWEEN 10 AND 13")) == 4
                assert await session.scalar(text("SELECT count(*) FROM channel_membership")) == 399000
                assert await session.scalar(text("SELECT count(*) FROM contact WHERE id BETWEEN 20 AND 719")) == 700
                for table, expected_refs in (("flow_delivery", 500), ("join_request", 100), ("departure_event", 100)):
                    assert await session.scalar(text("SELECT count(*) FROM " + table)) == expected_refs
                native = statements[-1].compile(dialect=store.kw["bind"].dialect, compile_kwargs={"literal_binds": True})
                plan = (await session.scalar(text("EXPLAIN (FORMAT JSON) " + str(native))))[0]
                assert any(node.get("Relation Name") == "channel_membership" and node["Node Type"] == "Index Only Scan"
                           for node in _plan_nodes(plan["Plan"]))
                # All eleven FK guards, including active scenario state, stay in the materialized eligibility query.
                assert "eligible_contacts AS MATERIALIZED" in str(native)
                assert "OFFSET 0" not in str(native)
                assert "NOT contact.bot_started" in str(native)
                scan = scans[-1].compile(dialect=store.kw["bind"].dialect, compile_kwargs={"literal_binds": True})
                scan_plan = (await session.scalar(text("EXPLAIN (FORMAT JSON) " + str(scan))))[0]
                assert any(node.get("Relation Name") == "contact" and node.get("Index Name") == "ix_contact_transient_retention"
                           for node in _plan_nodes(scan_plan["Plan"]))
                assert str(native).count("NOT (EXISTS") == 11
                assert "flow_execution_state" in str(native)
                await session.rollback()
    # A busy bounded prefix may yield zero, but must never block or delete it.
    async with store() as holder, holder.begin():
        await holder.execute(select(Contact.id).where(Contact.id == 14).with_for_update())
        async with asyncio.timeout(2.5), store() as session, session.begin():
            await _retention_limits(session)
            assert await prune_contacts(session, now, KEY, limit=1) == 0
            assert await session.get(Contact, 14)
            await session.rollback()
    async with store() as session, session.begin():
        assert await prune_contacts(session, now, KEY, limit=1) == 1
        await session.rollback()
    async with store() as session:
        assert await session.scalar(text("SELECT count(*) FROM contact")) == 400002
        assert await session.scalar(text("SELECT count(*) FROM contact_registry")) == 0
        assert await session.scalar(text("SELECT count(*) FROM contact_registry_counter")) == 0


async def test_terminal_jobs_prune_oldest_preserve_live_and_rollback(store: Any) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    async with store() as session, session.begin():
        for identifier, status, updated in (
            (1, "completed", old + timedelta(days=1)),
            (2, "completed", old), (3, "failed", old), (4, "cancelled", old),
            (5, "pending", old), (6, "completed", now),
        ):
            session.add(DeliveryJob(id=identifier, source_kind="greeting_delivery", source_id=identifier,
                                    dedupe_key=f"job-{identifier}", status=status, lane="urgent",
                                    due_at=old, next_attempt_at=old, updated_at=updated))
    with pytest.raises(RuntimeError):
        async with store() as session, session.begin():
            assert await archive_batch(session, "jobs", now, limit=1) == 1
            raise RuntimeError("rollback")
    async with store() as session, session.begin():
        assert await session.scalar(select(func.count()).select_from(DeliveryJob)) == 6
        assert await session.scalar(select(func.count()).select_from(JobReceipt)) == 0
        assert await archive_batch(session, "jobs", now, limit=1) == 1
        assert await session.get(DeliveryJob, 2) is None
        assert await session.scalar(select(JobReceipt.source_id)) == 2
        assert await archive_batch(session, "jobs", now) == 3
        assert (await session.scalars(select(DeliveryJob.id).order_by(DeliveryJob.id))).all() == [5, 6]


async def test_departure_batches_preserve_farewell_refs_future_rows_and_rollback(store: Any) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    async with store() as session, session.begin():
        session.add(FlowDelivery(id=1, bot_id=1, channel_id=1, contact_id=1, version_id=1,
                                 event_key="protected-farewell", status="completed", created_at=old))
        await session.flush()
        await session.execute(text("""INSERT INTO departure_event
          (id,bot_id,owner_id,channel_id,contact_id,telegram_update_id,reason,occurred_at)
          SELECT n,1,1,1,1,n,'left',:old FROM generate_series(1,1002)n"""), {"old": old})
        await session.execute(text("UPDATE departure_event SET occurred_at=:now WHERE id=1001"), {"now": now})
        await session.execute(text("UPDATE departure_event SET farewell_delivery_id=1 WHERE id=1002"))
    for requested, expected in ((1000, 250), (500, 250), (73, 73)):
        async with asyncio.timeout(2.5), store() as session, session.begin():
            await _retention_limits(session)
            assert await prune_terminal(session, "departure_event", now, limit=requested) == expected
            assert await session.scalar(text("SELECT count(*) FROM departure_event WHERE id>=1001")) == 2
            assert await session.scalar(text("SELECT count(*) FROM contact")) == 2
            await session.rollback()
    async with store() as session:
        assert await session.scalar(text("SELECT count(*) FROM departure_event")) == 1002


async def test_three_day_boundary_uses_completion_and_preserves_live_work(store: Any) -> None:
    now = datetime.now(UTC)
    boundary = now - timedelta(days=3)
    async with store() as session, session.begin():
        session.add_all([
            InboxEvent(source_key="interface", update_id=800+i, payload={}, status=status,
                       received_at=now-timedelta(days=20), processed_at=finished)
            for i, (status, finished) in enumerate([
                ("completed", boundary-timedelta(microseconds=1)),
                ("completed", boundary), ("completed", now), ("retry", boundary-timedelta(days=1)),
            ])
        ])
        await session.flush()
        assert await archive_batch(session, "inbox", now) == 1
        assert await archive_batch(session, "inbox", now) == 0
        assert set(await session.scalars(select(InboxEvent.update_id))) == {801, 802, 803}
        assert await session.get(InboxReceipt, ("interface", 800))


async def test_operations_cursor_passes_protected_prefix_and_revisits_it(store: Any) -> None:
    from gramly_welcome.retention_cleanup import FLOW_SCAN_LIMIT

    now = datetime.now(UTC)
    old = now - timedelta(days=4)
    async with store() as session, session.begin():
        await session.execute(text("""INSERT INTO flow_delivery
          (id,bot_id,channel_id,contact_id,version_id,event_key,status,created_at,completed_at)
          SELECT n,1,1,1,1,'cursor:'||n,'completed',:old,:old
          FROM generate_series(1,:total)n"""), {"old": old, "total": FLOW_SCAN_LIMIT+1})
        await session.execute(text("""INSERT INTO delivery_operation
          (id,flow_delivery_id,step_id,position,operation_type,payload,media,status,attempts,due_at,error)
          SELECT n,n,1,0,'text','{}','[]','sent',1,:old,
          CASE WHEN n<=:cap THEN 'uncertain' ELSE '' END
          FROM generate_series(1,:total)n"""),
          {"old": old, "cap": FLOW_SCAN_LIMIT, "total": FLOW_SCAN_LIMIT+1})
    progress: dict[str, Any] = {}
    async with store() as session, session.begin():
        assert await archive_batch(session, "operations", now, progress=progress) == 0
        assert progress["after_id"] == FLOW_SCAN_LIMIT
    async with store() as session, session.begin():
        assert await archive_batch(session, "operations", now, progress=progress) == 2
        assert await session.get(DeliveryOperation, 1)
        assert await session.get(DeliveryOperation, FLOW_SCAN_LIMIT+1) is None
        assert await archive_batch(session, "operations", now, progress=progress) == 0
        assert await archive_batch(session, "operations", now, progress=progress) == 0
        assert progress["after_id"] == 0 and progress["passes"] == 1
    async with store() as session, session.begin():
        await session.execute(text("UPDATE delivery_operation SET error='' WHERE id=1"))
        assert await archive_batch(session, "operations", now, progress=progress) == 2
        await session.rollback()
    async with store() as session:
        assert await session.get(DeliveryOperation, 1)
        assert await session.scalar(select(func.sum(DeliveryOperationHistoryDaily.count))) == 1


async def test_contact_three_days_preserves_weekly_activity_and_registry(store: Any) -> None:
    now = datetime.now(UTC)
    async with store() as session, session.begin():
        await session.execute(text("DELETE FROM contact WHERE id=2"))
        session.add_all([
            Contact(id=2, bot_id=1, telegram_id=21, first_seen_at=now-timedelta(days=4),
                    last_seen_at=now-timedelta(days=4)),
            Contact(id=3, bot_id=1, telegram_id=22, first_seen_at=now-timedelta(days=9),
                    last_seen_at=now-timedelta(days=3)),
            Contact(id=4, bot_id=1, telegram_id=23, first_seen_at=now-timedelta(days=9),
                    last_seen_at=now-timedelta(days=3, microseconds=1)),
        ])
        await session.flush()
        await backfill_contact_registry(session, KEY)
        before = await session.scalar(select(contacts_ever_query()))
        assert await prune_contacts(session, now, KEY) == 1
        assert await session.get(Contact, 2) and await session.get(Contact, 3)
        assert await session.get(Contact, 4) is None
        assert await session.scalar(select(contacts_ever_query())) == before


async def test_terminal_job_with_existing_source_survives_disagreement(store: Any) -> None:
    now = datetime.now(UTC)
    old = now-timedelta(days=4)
    async with store() as session, session.begin():
        session.add(FlowDelivery(id=1, bot_id=1, channel_id=1, contact_id=1, version_id=1,
                                 event_key="live-source", status="processing", created_at=old))
        await session.flush()
        session.add(DeliveryOperation(id=1, flow_delivery_id=1, step_id=1, position=0,
                                     operation_type="text", status="retry", due_at=now+timedelta(days=1)))
        session.add(DeliveryJob(id=1, source_kind="delivery_operation", source_id=1,
                               status="completed", due_at=old, next_attempt_at=old,
                               updated_at=old, dedupe_key="delivery_operation:1"))
        await session.flush()
        assert await archive_batch(session, "jobs", now) == 0
        assert await session.get(DeliveryJob, 1)
        assert await session.scalar(select(func.count()).select_from(JobReceipt)) == 0


async def test_contact_delete_rechecks_references_after_lock(
    store: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gramly_welcome import retention_stats

    register = retention_stats.register_contacts

    async def new_reference(session: Any, rows: Any, key: str) -> int:
        added = await register(session, rows, key)
        # Simulate a newly visible FK between eligibility selection and deletion.
        await session.execute(text("""INSERT INTO channel_membership
          (id,channel_id,contact_id,status,last_update_id) VALUES (1,1,2,'active',1)"""))
        return added

    monkeypatch.setattr(retention_stats, "register_contacts", new_reference)
    async with store() as session, session.begin():
        assert await prune_contacts(session, datetime.now(UTC), KEY) == 0
        assert await session.get(Contact, 2)
        assert await session.scalar(text("SELECT count(*) FROM channel_membership")) == 1


@pytest.mark.parametrize("failed_category", ["operations", "operations_sql", "operations_sql_minimum", "registry", "reconciliation"])
async def test_cleanup_failure_stops_deletion_for_the_rest_of_the_cycle(
    store: Any, monkeypatch: pytest.MonkeyPatch, failed_category: str,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from gramly_welcome import retention_cleanup, retention_stats

    async with store() as session, session.begin():
        session.add(FeatureFlag(key="history_cleanup", enabled=True,
                               config={"registry_verified": True, "restore_verified": True,
                                       "batch_limits": {"operations": 1} if failed_category == "operations_sql_minimum" else {}}))
    from sqlalchemy.exc import DBAPIError

    timeout = RuntimeError("isolated SQL timeout")
    timeout.sqlstate = "57014"  # type: ignore[attr-defined]
    failure = DBAPIError(None, None, timeout) if failed_category.startswith("operations_sql") else TimeoutError("isolated timeout")
    archive = AsyncMock(side_effect=failure if failed_category.startswith("operations") else None)
    prune = AsyncMock()
    monkeypatch.setattr(retention_cleanup, "archive_batch", archive)
    monkeypatch.setattr(retention_cleanup, "prune_contacts", prune)
    monkeypatch.setattr(retention_stats, "registry_ready", AsyncMock(return_value=True))
    monkeypatch.setattr(retention_stats, "backfill_contact_registry", AsyncMock(
        return_value=0, side_effect=TimeoutError("registry timeout") if failed_category == "registry" else None))
    if failed_category == "reconciliation":
        monkeypatch.setattr(maintenance, "reconcile_inbox_sources", AsyncMock(side_effect=TimeoutError("scheduler timeout")))
    monkeypatch.setattr(maintenance, "get_settings", lambda: SimpleNamespace(contact_registry_hmac_key=KEY))
    monkeypatch.setattr(maintenance, "independent_session", store)
    monkeypatch.setattr(maintenance, "cleanup_safe", AsyncMock(return_value=True))
    monkeypatch.setattr(maintenance, "daily_statements", lambda _: {})
    monkeypatch.setattr(maintenance, "ensure_weekly_snapshot", AsyncMock())
    await maintenance.maintain()
    if failed_category.startswith("operations"):
        archive.assert_awaited_once()
    else:
        archive.assert_not_awaited()
    prune.assert_not_awaited()
    async with store() as session:
        flag = await session.get(FeatureFlag, "history_cleanup")
        assert flag and not flag.config["last_guard_safe"]
        if failed_category.startswith("operations_sql"):
            assert flag.config["batch_limits"]["operations"] == (2 if failed_category == "operations_sql_minimum" else 125)
            if failed_category == "operations_sql_minimum":
                assert archive.await_args is not None
                assert archive.await_args.kwargs["limit"] == 2
                archive.side_effect = None
                archive.return_value = 0
                prune.return_value = 0
                await maintenance.maintain()
                await session.refresh(flag)
                assert flag.config["last_guard_safe"]
                assert flag.config["batch_limits"]["operations"] == 4


async def test_readonly_registry_verification_rejects_missing_entries_and_counter_drift(store: Any) -> None:
    import importlib.util

    path = Path(__file__).parents[3] / "ops/welcome/verify_retention_registry.py"
    spec = importlib.util.spec_from_file_location("verify_retention_registry", path)
    assert spec and spec.loader
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    async with store() as session, session.begin():
        await backfill_contact_registry(session, KEY)
        await backfill_contact_registry(session, KEY)
    result = await verifier.check(store, KEY, {})
    assert result["contacts_complete"] and result["counters_complete"]
    assert result["contacts_checked"] == result["registered_total"] == 2
    async with store() as session, session.begin():
        await session.execute(text("UPDATE contact_registry_counter SET registered=registered+1"))
    with pytest.raises(ValueError, match="counter mismatch"):
        await verifier.check(store, KEY, {})
    async with store() as session, session.begin():
        await session.execute(text("DELETE FROM contact_registry"))
    with pytest.raises(ValueError, match="contact registry mismatch"):
        await verifier.check(store, KEY, {})


async def test_frozen_backlog_cutoff_does_not_shorten_receipt_retention(store: Any) -> None:
    current = datetime.now(UTC)
    frozen = current - timedelta(days=10)
    async with store() as session, session.begin():
        session.add(InboxEvent(source_key="bot:1", update_id=999, payload={}, status="completed",
                               processed_at=frozen - timedelta(days=4)))
        await session.flush()
        assert await archive_batch(session, "inbox", frozen) == 1
        receipt = await session.get(InboxReceipt, ("bot:1", 999))
        assert receipt and receipt.expires_at >= current + timedelta(days=180)


async def test_missing_completion_time_cannot_expire_from_creation_time(store: Any) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=30)
    async with store() as session, session.begin():
        session.add(FlowDelivery(id=1, bot_id=1, channel_id=1, contact_id=1, version_id=1,
                                 event_key="unknown-completion", status="completed", created_at=old))
        session.add(InboxEvent(source_key="bot:1", update_id=1000, payload={}, status="completed",
                               received_at=old))
        await session.flush()
        session.add(DeliveryOperation(id=1, flow_delivery_id=1, step_id=1, position=0,
                                      operation_type="text", status="sent", due_at=old))
    async with store() as session, session.begin():
        for category in ("operations", "flows", "inbox"):
            assert await archive_batch(session, category, now) == 0
        assert await session.get(DeliveryOperation, 1)
        assert await session.get(FlowDelivery, 1)
        assert await session.scalar(select(func.count()).select_from(InboxEvent)) == 1


async def test_terminal_source_job_compacts_but_future_or_uncertain_source_stays(store: Any) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    async with store() as session, session.begin():
        session.add(FlowDelivery(id=1, bot_id=1, channel_id=1, contact_id=1, version_id=1,
                                 event_key="job-source", status="completed", completed_at=old, created_at=old))
        await session.flush()
        for n, due, error in ((1, old, ""), (2, now+timedelta(days=1), ""), (3, old, "uncertain")):
            session.add(DeliveryOperation(id=n, flow_delivery_id=1, step_id=1, position=n,
                                          operation_type="text", status="sent", due_at=due, error=error))
            session.add(DeliveryJob(id=n, lane="urgent", source_kind="delivery_operation", source_id=n,
                                   dedupe_key=f"delivery_operation:{n}", status="completed", due_at=old,
                                   next_attempt_at=old, updated_at=old))
    async with store() as session, session.begin():
        assert await archive_batch(session, "jobs", now) == 1
        assert await session.get(DeliveryOperation, 1)
        assert await session.get(JobReceipt, "delivery_operation:1")
        assert await session.get(DeliveryJob, 2)
        assert await session.get(DeliveryJob, 3)


async def test_old_terminal_chain_with_future_operation_remains_protected(store: Any) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=4)
    async with store() as session, session.begin():
        session.add(FlowDelivery(id=7100, bot_id=1, channel_id=1, contact_id=1, version_id=1,
                                 event_key="future-terminal", status="completed", created_at=old, completed_at=old))
        await session.flush()
        session.add(DeliveryOperation(id=7100, flow_delivery_id=7100, step_id=1, position=0,
                                     operation_type="text", payload={}, media=[], status="sent",
                                     due_at=now+timedelta(days=1), error=""))
    async with store() as session, session.begin():
        assert await archive_batch(session, "operations", now) == 0
        assert await archive_batch(session, "flows", now) == 0
        assert await session.get(DeliveryOperation, 7100)


async def test_flow_cursor_passes_parents_with_remaining_operations(store: Any) -> None:
    from gramly_welcome.retention_cleanup import FLOW_SCAN_LIMIT

    now = datetime.now(UTC)
    old = now - timedelta(days=4)
    async with store() as session, session.begin():
        await session.execute(text("""INSERT INTO flow_delivery
          (id,bot_id,channel_id,contact_id,version_id,event_key,status,created_at,completed_at)
          SELECT n,1,1,1,1,'flow-cursor:'||n,'completed',:old,:old
          FROM generate_series(1,:total)n"""), {"old": old, "total": FLOW_SCAN_LIMIT+1})
        await session.execute(text("""INSERT INTO delivery_operation
          (id,flow_delivery_id,step_id,position,operation_type,payload,media,status,attempts,due_at,error)
          SELECT n,n,1,0,'text','{}','[]','sent',1,:old,''
          FROM generate_series(1,:total)n"""), {"old": old, "total": FLOW_SCAN_LIMIT})
    progress: dict[str, Any] = {}
    async with store() as session, session.begin():
        assert await archive_batch(session, "flows", now, progress=progress) == 0
        assert progress["after_id"] == FLOW_SCAN_LIMIT
    async with store() as session, session.begin():
        assert await archive_batch(session, "flows", now, progress=progress) == 1
        assert await session.get(FlowDelivery, FLOW_SCAN_LIMIT+1) is None
        assert await session.get(FlowDelivery, 1)
        assert await archive_batch(session, "flows", now, progress=progress) == 0
        assert progress["passes"] == 1


async def test_membership_cursor_passes_protected_prefix_and_revisits_it(
    store: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gramly_welcome import retention_cleanup

    monkeypatch.setattr(retention_cleanup, "FLOW_SCAN_LIMIT", 1)
    now = datetime.now(UTC)
    old = now - timedelta(days=4)
    async with store() as session, session.begin():
        await session.execute(text("""INSERT INTO channel_membership
          (id,channel_id,contact_id,status,last_update_id,left_at)
          VALUES (1,1,1,'left',1,:old),(2,1,2,'left',2,:old)"""), {"old": old})
        await session.execute(text("""INSERT INTO departure_event
          (id,bot_id,owner_id,channel_id,contact_id,telegram_update_id,reason,occurred_at)
          VALUES (1,1,1,1,1,1,'left',:old)"""), {"old": old})
        session.add(FeatureFlag(key="history_cleanup", enabled=True, config={}))
    async with store() as session, session.begin():
        flag = await session.get(FeatureFlag, "history_cleanup", with_for_update=True)
        assert flag
        progress: dict[str, Any] = {}
        assert await prune_terminal(session, "channel_membership", now, progress=progress) == 0
        flag.config = {"membership_progress": progress}
        assert progress["after_id"] == 1
    async with store() as session, session.begin():
        flag = await session.get(FeatureFlag, "history_cleanup", with_for_update=True)
        assert flag
        progress = dict(flag.config["membership_progress"])
        assert await prune_terminal(session, "channel_membership", now, progress=progress) == 1
        flag.config = {"membership_progress": progress}
        await session.rollback()
    async with store() as session, session.begin():
        flag = await session.get(FeatureFlag, "history_cleanup", with_for_update=True)
        assert flag and flag.config["membership_progress"]["after_id"] == 1
        progress = dict(flag.config["membership_progress"])
        assert await prune_terminal(session, "channel_membership", now, progress=progress) == 1
        assert await prune_terminal(session, "channel_membership", now, progress=progress) == 0
        assert progress["passes"] == 1 and progress["after_id"] == 0
        await session.execute(text("DELETE FROM departure_event WHERE id=1"))
        assert await prune_terminal(session, "channel_membership", now, progress=progress) == 1


@pytest.mark.parametrize("category", ["contacts", "jobs"])
async def test_bounded_cursor_crosses_protected_prefix_atomically(
    store: Any, monkeypatch: pytest.MonkeyPatch, category: str,
) -> None:
    from gramly_welcome import retention_cleanup

    monkeypatch.setattr(retention_cleanup, "FLOW_SCAN_LIMIT", 1)
    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    async with store() as session, session.begin():
        session.add(FeatureFlag(key="history_cleanup", enabled=True, config={}))
        if category == "contacts":
            contact = await session.get(Contact, 2)
            assert contact
            contact.last_seen_at = old
            session.add(Contact(id=3, bot_id=1, telegram_id=22, first_seen_at=old, last_seen_at=old))
            await session.flush()
            session.add(JoinRequest(id=1, bot_id=1, channel_id=1, contact_id=2,
                                    telegram_update_id=123, status="pending", created_at=old))
            await session.flush()
            await backfill_contact_registry(session, KEY)
        else:
            for n in (1, 2):
                session.add(DeliveryJob(id=n, lane="urgent", source_kind="greeting_delivery", source_id=n,
                                        dedupe_key=f"bounded-job:{n}", status="completed",
                                        due_at=now+timedelta(days=1) if n == 1 else old,
                                        next_attempt_at=old, updated_at=old))

    async def prune(session: Any, progress: dict[str, Any]) -> int:
        if category == "contacts":
            return await prune_contacts(session, now, KEY, progress=progress)
        return await archive_batch(session, "jobs", now, progress=progress)

    key = category + "_progress"
    async with store() as session, session.begin():
        flag = await session.get(FeatureFlag, "history_cleanup", with_for_update=True)
        assert flag
        progress: dict[str, Any] = {}
        assert await prune(session, progress) == 0
        assert progress["last_scanned"] == 1
        flag.config = {key: progress}
        first_id = progress["after_id"]
    async with store() as session, session.begin():
        flag = await session.get(FeatureFlag, "history_cleanup", with_for_update=True)
        assert flag
        progress = dict(flag.config[key])
        assert await prune(session, progress) == 1
        flag.config = {key: progress}
        await session.rollback()
    async with store() as session, session.begin():
        flag = await session.get(FeatureFlag, "history_cleanup", with_for_update=True)
        assert flag and flag.config[key]["after_id"] == first_id
        progress = dict(flag.config[key])
        assert await prune(session, progress) == 1
        assert await prune(session, progress) == 0
        assert progress["passes"] == 1 and progress["after_id"] == 0
        if category == "contacts":
            assert await session.get(Contact, 2)
            assert await session.get(Contact, 3) is None
            assert await session.scalar(select(contacts_ever_query())) == 3
            await session.execute(text("DELETE FROM join_request WHERE id=1"))
        else:
            assert await session.get(DeliveryJob, 1)
            assert await session.get(DeliveryJob, 2) is None
            assert await session.get(JobReceipt, "bounded-job:2")
            await session.execute(text("UPDATE delivery_job SET due_at=:old,updated_at=:old WHERE id=1"), {"old": old})
        assert await prune(session, progress) == 1


@pytest.mark.parametrize("category", ["operations", "flows"])
async def test_productive_window_drains_before_cursor_advances(
    store: Any, monkeypatch: pytest.MonkeyPatch, category: str,
) -> None:
    from gramly_welcome import retention_cleanup

    monkeypatch.setattr(retention_cleanup, "FLOW_SCAN_LIMIT", 3)
    now = datetime.now(UTC)
    old = now - timedelta(days=4)
    async with store() as session, session.begin():
        await session.execute(text("""INSERT INTO flow_delivery
          (id,bot_id,channel_id,contact_id,version_id,event_key,status,created_at,completed_at)
          SELECT n,1,1,1,1,'drain:'||n,'completed',:old,:old
          FROM generate_series(1,4)n"""), {"old": old})
        if category == "operations":
            await session.execute(text("""INSERT INTO delivery_operation
              (id,flow_delivery_id,step_id,position,operation_type,payload,media,status,attempts,due_at,error)
              SELECT n,n,1,0,'text','{}','[]','sent',1,:old,''
              FROM generate_series(1,4)n"""), {"old": old})
    progress: dict[str, Any] = {}
    affected = 0
    for _ in range(12):
        async with store() as session, session.begin():
            affected += await archive_batch(session, category, now, limit=2 if category == "operations" else 1,
                                            progress=progress)
        if progress.get("passes"):
            break
    assert progress.get("passes") == 1
    assert affected == (8 if category == "operations" else 4)


async def test_contact_window_drains_without_full_sweep_per_small_batch(
    store: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gramly_welcome import retention_cleanup

    monkeypatch.setattr(retention_cleanup, "FLOW_SCAN_LIMIT", 3)
    now = datetime.now(UTC)
    old = now - timedelta(days=8)
    async with store() as session, session.begin():
        await session.execute(text("DELETE FROM contact WHERE id=2"))
        session.add_all([Contact(id=n, bot_id=1, telegram_id=10000+n, first_seen_at=old,
                                last_seen_at=old, bot_started=False, consent_status="none") for n in range(100,104)])
    progress: dict[str, Any] = {}
    affected = 0
    for _ in range(12):
        async with store() as session, session.begin():
            affected += await prune_contacts(session, now, KEY, limit=1, progress=progress)
        if progress.get("passes"):
            break
    assert progress.get("passes") == 1
    assert affected == 4
