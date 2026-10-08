from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome.admin_dashboard_metrics import high_activity_owner_ids, reachable_contacts
from gramly_welcome.models import Contact, ManagedBot, Owner


def test_weekly_threshold_deduplicates_owner_and_telegram_user() -> None:
    sql = str(high_activity_owner_ids(datetime.now(UTC)).compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "DISTINCT" in sql
    assert "managed_bot.owner_id" in sql
    assert "personal_dialog_started_at" in sql
    assert "bot_started" in sql


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")
async def test_weekly_owner_threshold_and_reachable_audience_after_transfer() -> None:
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    owner_ids: list[int] = []
    try:
        async with sessions() as session:
            nonce = uuid.uuid4().int % 1_000_000_000
            first = Owner(telegram_id=-nonce)
            second = Owner(telegram_id=-(nonce + 1))
            session.add_all([first, second])
            await session.flush()
            owner_ids = [first.id, second.id]
            bots = [
                ManagedBot(
                    owner_id=first.id, public_id=uuid.uuid4(), telegram_id=-(nonce + i + 2),
                    username=f"dashboard_{i}", display_name="Dashboard test", token_ciphertext="test",
                    webhook_secret="test", path_secret="test", is_active=True,
                ) for i in range(2)
            ]
            session.add_all(bots)
            await session.flush()
            now = datetime.now(UTC)
            contacts = [
                Contact(
                    bot_id=bots[0].id, telegram_id=-(nonce + 1000 + i), bot_started=True,
                    consent_status="active", consented_at=now - timedelta(hours=1), personal_dialog_started_at=now - timedelta(hours=1), delivery_status="live",
                ) for i in range(100)
            ]
            contacts += [
                Contact(
                    bot_id=bots[1].id, telegram_id=-(nonce + 1000 + i), bot_started=True,
                    consent_status="active", consented_at=now - timedelta(hours=1), personal_dialog_started_at=now - timedelta(hours=1), delivery_status="live",
                ) for i in range(20)
            ]
            contacts += [
                Contact(bot_id=bots[1].id, telegram_id=-(nonce + 2000), bot_started=True,
                        consent_status="unsubscribed", consented_at=now, personal_dialog_started_at=now, delivery_status="live"),
                Contact(bot_id=bots[1].id, telegram_id=-(nonce + 2001), bot_started=True,
                        consent_status="active", consented_at=now, personal_dialog_started_at=now, delivery_status="dead"),
                Contact(bot_id=bots[1].id, telegram_id=-(nonce + 2002), bot_started=False,
                        consent_status="active", consented_at=now, personal_dialog_started_at=now, delivery_status="live"),
                Contact(bot_id=bots[1].id, telegram_id=-(nonce + 2003), bot_started=True,
                        consent_status="active", consented_at=now - timedelta(days=8), personal_dialog_started_at=now - timedelta(days=8), delivery_status="live"),
            ]
            session.add_all(contacts)
            await session.flush()

            selected = list(await session.scalars(high_activity_owner_ids(now)))
            assert first.id in selected
            count = await session.scalar(
                select(func.count(func.distinct(Contact.telegram_id)))
                .join(ManagedBot, ManagedBot.id == Contact.bot_id)
                .where(ManagedBot.owner_id == first.id, *reachable_contacts())
            )
            assert count == 101  # 100 recent unique plus one older consent

            bots[0].owner_id = second.id
            await session.flush()
            selected_after_transfer = list(await session.scalars(high_activity_owner_ids(now)))
            assert first.id not in selected_after_transfer
            assert second.id in selected_after_transfer

            bots[0].is_active = False
            await session.flush()
            assert second.id not in list(await session.scalars(high_activity_owner_ids(now)))
            await session.rollback()
    finally:
        if owner_ids:
            async with sessions() as session:
                await session.execute(delete(Owner).where(Owner.id.in_(owner_ids)))
                await session.commit()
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

    def record(_connection: object, _cursor: object, statement: str, *_args: object) -> None:
        if "FROM (SELECT DISTINCT delivery_operation.flow_delivery_id" in statement:
            statements.append(statement)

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
            session.add_all([Channel(id=n,bot_id=n,telegram_id=-n,title="Isolated") for n in (1,2)])
            session.add(Contact(id=1,bot_id=1,telegram_id=20,bot_started=True))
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
        sources = await collect_sources(sessions, now)
        assert all(value is not None for value in sources.values())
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
