from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome.admin_dashboard_metrics import high_activity_owner_ids
from gramly_welcome.models import Base, Contact, ContentFlow, ContentFlowVersion, ManagedBot, Owner


def test_weekly_threshold_deduplicates_owner_and_telegram_user() -> None:
    sql = str(high_activity_owner_ids(datetime.now(UTC)).compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "DISTINCT" in sql
    assert "managed_bot.owner_id" in sql
    assert "first_seen_at" in sql
    assert "personal_dialog_started_at" not in sql
    assert "bot_started" not in sql
    assert "EXISTS" in sql
    assert "content_flow_version.status" in sql


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")
async def test_weekly_owner_threshold_counts_all_new_contacts_with_published_welcome() -> None:
    from sqlalchemy import text

    schema = "weekly_owners_" + uuid.uuid4().hex
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"],
        connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add_all([Owner(id=i, telegram_id=i) for i in (1, 2)])
            await session.flush()
            bots = [ManagedBot(id=i, owner_id=1, public_id=uuid.uuid4(), telegram_id=i+10,
                display_name="Isolated", token_ciphertext="test", webhook_secret="test",
                path_secret="test", is_active=True) for i in (1, 2, 3)]
            session.add_all(bots)
            await session.flush()
            flows = [ContentFlow(id=i, bot_id=i, name="Welcome", kind="welcome") for i in (1, 2, 3)]
            session.add_all(flows)
            await session.flush()
            versions = [ContentFlowVersion(id=i, flow_id=i, version=1,
                status="draft" if i==3 else "published", author_telegram_id=1) for i in (1, 2, 3)]
            session.add_all(versions)
            session.add_all([Contact(bot_id=1, telegram_id=i, first_seen_at=now-timedelta(days=1),
                bot_started=False, consent_status="blocked", delivery_status="dead") for i in range(100)])
            session.add_all([Contact(bot_id=2, telegram_id=i, first_seen_at=now-timedelta(days=1))
                for i in range(20)])
            session.add_all([Contact(bot_id=3, telegram_id=i+1000, first_seen_at=now-timedelta(days=1))
                for i in range(101)])
            session.add_all([Contact(bot_id=1, telegram_id=2000, first_seen_at=now-timedelta(days=7,microseconds=1)),
                Contact(bot_id=1, telegram_id=2001, first_seen_at=now)])
            await session.flush()
            assert 1 not in list(await session.scalars(high_activity_owner_ids(now)))
            session.add(Contact(bot_id=1, telegram_id=2002, first_seen_at=now-timedelta(days=7)))
            await session.flush()
            assert 1 in list(await session.scalars(high_activity_owner_ids(now)))
            bots[0].owner_id = 2
            await session.flush()
            selected = list(await session.scalars(high_activity_owner_ids(now)))
            assert 1 not in selected and 2 in selected
            flows[0].kind = "farewell"
            await session.flush()
            assert 2 not in list(await session.scalars(high_activity_owner_ids(now)))
            flows[0].kind = "welcome"
            flows[0].is_active = False
            await session.flush()
            assert 2 not in list(await session.scalars(high_activity_owner_ids(now)))
            flows[0].is_active = True
            bots[0].is_active = False
            await session.flush()
            assert 2 not in list(await session.scalars(high_activity_owner_ids(now)))
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")
async def test_legacy_reuses_one_daily_scan_and_preserves_live_and_archived_metrics() -> None:
    from sqlalchemy import event, text

    from gramly_welcome.admin_dashboard_metrics import legacy_dashboard
    from gramly_welcome.dashboard_collect import collect_sources, period, sample
    from gramly_welcome.models import (
        Base,
        Channel,
        ContentFlow,
        ContentFlowVersion,
        ContentStep,
        DeliveryHistoryDaily,
        DeliveryOperation,
        FlowDelivery,
    )

    schema = "legacy_metrics_" + uuid.uuid4().hex
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"],
        connect_args={"server_settings":{"search_path":schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    boundary = period(7, now)
    statements: list[str] = []
    audience_plan_settings: list[str] = []

    def record(_connection: object, _cursor: object, statement: str, *_args: object) -> None:
        if "FROM (SELECT DISTINCT delivery_operation.flow_delivery_id" in statement:
            statements.append(statement)
        if statement == "SET LOCAL enable_nestloop=off":
            audience_plan_settings.append(statement)

    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add_all([Owner(id=1,telegram_id=1),Owner(id=2,telegram_id=2)])
            await session.flush()
            session.add_all([ManagedBot(id=n,owner_id=n,public_id=uuid.uuid4(),telegram_id=n+10,
                display_name="Isolated",token_ciphertext="isolated",webhook_secret="isolated",path_secret="isolated") for n in (1,2)])
            await session.flush()
            session.add_all([Channel(connection_enabled=True, is_active=True, id=n,bot_id=n,telegram_id=-n,title="Isolated") for n in (1,2)])
            session.add_all([
                Contact(id=1,bot_id=1,telegram_id=20,bot_started=True,
                    personal_dialog_started_at=now,consent_status="active"),
                Contact(id=2,bot_id=2,telegram_id=20,bot_started=True,
                    personal_dialog_started_at=now,consent_status="active"),
                Contact(id=3,bot_id=2,telegram_id=21,bot_started=True,
                    personal_dialog_started_at=now,consent_status="blocked",delivery_status="dead"),
            ])
            session.add_all([ContentFlow(id=1,bot_id=1,name="Welcome",kind="welcome"),
                ContentFlow(id=2,bot_id=1,name="Farewell",kind="farewell"),
                ContentFlow(id=3,bot_id=2,name="Archive only",kind="welcome")])
            await session.flush()
            session.add_all([ContentFlowVersion(id=n,flow_id=n,version=1,status="published",author_telegram_id=1) for n in (1,2,3)])
            await session.flush()
            session.add(ContentStep(id=1,version_id=1,position=0,payload={}))
            session.add_all([FlowDelivery(id=n,bot_id=1,channel_id=1,contact_id=1,version_id=version,
                event_key=f"isolated:{n}",status=status,created_at=created,completed_at=created,
                retention_expired_window=marker) for n,version,status,created,marker in (
                    (1,1,"completed",boundary,False),
                    (2,1,"partial",boundary,True),
                    (3,2,"failed",boundary,False),
                    (4,1,"completed",boundary-timedelta(microseconds=1),False),
                )])
            await session.flush()
            session.add_all([DeliveryOperation(id=n,flow_delivery_id=1,step_id=1,position=n,
                operation_type="text",status="cancelled",error="join_request_window_expired",due_at=boundary) for n in (1,2)])
            session.add(DeliveryOperation(id=3,flow_delivery_id=2,step_id=1,position=0,
                operation_type="text",status="cancelled",error="join_request_window_expired",due_at=boundary))
            # Two expired operations count one chain; a retained marker survives
            # deleted operation details. Archived-only owners retain milestones.
            day=(boundary+timedelta(hours=3)).date()
            session.add_all([
                DeliveryHistoryDaily(bot_id=1,channel_id=1,version_id=1,day=day,status="completed",kind="welcome",count=3,expired_window_count=2),
                DeliveryHistoryDaily(bot_id=1,channel_id=1,version_id=1,day=day,status="partial",kind="welcome",count=2,expired_window_count=1),
                DeliveryHistoryDaily(bot_id=2,channel_id=2,version_id=3,day=(period(90,now)-timedelta(days=1)).date(),status="completed",kind="welcome",count=5,expired_window_count=0),
            ])
        event.listen(engine.sync_engine,"before_cursor_execute",record)
        async with sessions() as session:
            previous_nestloop = await session.scalar(text("SHOW enable_nestloop"))
        sources = await collect_sources(sessions, now)
        assert all(value is not None for value in sources.values())
        assert len(audience_plan_settings) == 1
        assert sources["audience"]["audience"] == {
            "unique_people": 1, "bot_subscriptions": 2, "all_contacts": 3,
        }
        assert sources["audience"]["audience_owners"] == 2
        async with sessions() as session:
            assert await session.scalar(text("SHOW enable_nestloop")) == previous_nestloop
        assert len(statements) == 1  # One 90-day history read for the entire cycle.
        for days in (7,30,90):
            statements.clear()
            async with sessions() as session,session.begin():
                await session.execute(text("SET TRANSACTION READ ONLY"))
                await session.execute(text("SET LOCAL statement_timeout='2s'"))
                result=cast(dict[str, Any], await legacy_dashboard(session,days,as_of=now))
            completed=4 if days==7 else 5
            assert result["delivery_health"]["completed"]==completed
            assert result["delivery_health"]["partial"]==3
            assert result["delivery_health"]["send_failed"]==0  # Farewell remains outside welcome health.
            assert result["delivery_health"]["expired_join_windows"]==5
            assert result["deliveries"]=={"completed":completed,"partial":3,"failed":1}
            assert sum(row["total"] for row in result["series"]["deliveries"])==completed+4
            assert result["activation_funnel"]["with_completed_delivery"]==2
            assert len(statements)==1
            statements.clear()
            params = {"since": period(days, now), "until": now, "days": days, "product": "hello"}
            async with sessions() as session, session.begin():
                measured = await sample(session, "hello", "legacy", params, sources)
                assert measured == result
                old_usage = await sample(session, "hello", "usage", params)
                usage = await sample(session, "hello", "usage", params, sources)
                def ordered(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
                    return sorted(rows, key=lambda item: (str(item.get("date", "")), item["status"]))
                assert ordered(usage.pop("series")) == ordered(old_usage.pop("series"))
                assert ordered(usage.pop("totals")) == ordered(old_usage.pop("totals"))
                assert usage == old_usage
            assert not statements  # Published blocks do not rescan raw history.
        async with sessions() as session,session.begin():
            channel=await session.get(Channel,2)
            assert channel
            channel.is_active=False
        async with sessions() as session:
            assert cast(dict[str, Any], await legacy_dashboard(session,7))["activation_funnel"]["with_completed_delivery"]==1
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
