from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.methods import SendMessage
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome.bot_diagnostics import record_incident
from gramly_welcome.flow_delivery import (
    cancel_delivery_operations,
    claim_operation_batch,
    close_temporary_delivery,
    finish_operation,
)
from gramly_welcome.models import (
    Base,
    Channel,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    DeliveryOperation,
    FlowDelivery,
    GreetingDelivery,
    JoinRequest,
    ManagedBot,
    Owner,
    WelcomeMessageVersion,
)
from gramly_welcome.repository import claim_delivery_batch, claim_join_request_batch
from gramly_welcome.workers import delivery as delivery_worker

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="PostgreSQL test database required")


@pytest.mark.parametrize("membership", [False, True, "diagnostics", "pacing", "slow_pacing", "slow_pacing_burst", "claim", "claim_finished", "claim_greeting", "claim_request"])
async def test_concurrent_claim_completion_and_cancellation(
    membership: bool | str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert DATABASE_URL
    schema = "flow_locks_" + uuid.uuid4().hex
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    attempted = asyncio.Event()

    def observe(_connection, _cursor, statement, _parameters, _context, _many):  # type: ignore[no-untyped-def]
        if ("FROM delivery_operation" in statement and "FOR UPDATE" in statement) or statement.startswith("UPDATE delivery_operation"):
            attempted.set()

    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        now = datetime.now(UTC)
        async with sessions() as session, session.begin():
            session.add(Owner(id=1, telegram_id=1))
            await session.flush()
            session.add(ManagedBot(id=1, public_id=uuid.uuid4(), owner_id=1, telegram_id=1, display_name="Isolated",
                token_ciphertext="isolated", path_secret="isolated", webhook_secret="isolated"))
            await session.flush()
            session.add_all([Channel(connection_enabled=True, is_active=True, id=1, bot_id=1, telegram_id=-1, title="Isolated"),
                Contact(id=1, bot_id=1, telegram_id=2), ContentFlow(id=1, bot_id=1, name="Isolated", kind="welcome")])
            await session.flush()
            session.add(ContentFlowVersion(id=1, flow_id=1, version=1, status="published", author_telegram_id=1))
            await session.flush()
            session.add_all([ContentStep(id=1, version_id=1, position=0), FlowDelivery(id=1, bot_id=1,
                channel_id=1, contact_id=1, version_id=1, event_key="isolated", status="processing", target_chat_id=3,
                target_expires_at=now+timedelta(minutes=5))])
            await session.flush()
            session.add(DeliveryOperation(id=1, flow_delivery_id=1, step_id=1, position=0,
                operation_type="text", status="processing", due_at=now, lease_owner="finisher"))

        if membership in {"claim", "claim_finished", "claim_greeting", "claim_request"}:
            key = 9000 + uuid.uuid4().int % 1_000_000
            model: Any = DeliveryOperation
            claim: Any = claim_operation_batch
            async with sessions() as session, session.begin():
                if membership == "claim_greeting":
                    model, claim = GreetingDelivery, claim_delivery_batch
                    session.add(WelcomeMessageVersion(id=1, bot_id=1, version=1, author_telegram_id=1, payload={"text":"isolated"}))
                    await session.flush()
                    session.add(GreetingDelivery(id=1, bot_id=1, channel_id=1, contact_id=1,
                        version_id=1, event_key="isolated", due_at=now))
                elif membership == "claim_request":
                    model, claim = JoinRequest, claim_join_request_batch
                    session.add(JoinRequest(id=1, bot_id=1, channel_id=1, contact_id=1,
                        telegram_update_id=1, status="scheduled", due_at=now))
                else:
                    operation = await session.get(DeliveryOperation, 1)
                    assert operation
                    operation.status, operation.lease_owner = "scheduled", None
                await session.execute(text(f"""CREATE FUNCTION guard_wait() RETURNS boolean
                    LANGUAGE plpgsql VOLATILE AS $$ BEGIN
                    PERFORM pg_advisory_xact_lock({key}); RETURN TRUE; END; $$"""))
            injected = False

            def gate(_connection, _cursor, statement, parameters, _context, _many):  # type: ignore[no-untyped-def]
                nonlocal injected
                if not injected and "row_number() OVER" in statement:
                    condition = f"WHERE {model.__tablename__}.status"
                    assert condition in statement
                    statement = statement.replace(condition,
                        f"WHERE guard_wait() AND {model.__tablename__}.status", 1)
                    injected = True
                return statement, parameters

            stale_claim = None
            event.listen(engine.sync_engine, "before_cursor_execute", gate, retval=True)
            try:
                async with sessions() as blocker, blocker.begin():
                    await blocker.execute(text(f"SELECT pg_advisory_xact_lock({key})"))

                    async def rival() -> list[Any]:
                        async with sessions() as session:
                            return list(await claim(session, worker_id="stale", limit=16, lease_seconds=180))

                    stale_claim = asyncio.create_task(rival())
                    async with asyncio.timeout(2):
                        while not await blocker.scalar(text(f"""SELECT count(*) FROM pg_locks
                            WHERE locktype='advisory' AND objid={key} AND NOT granted""")):
                            await asyncio.sleep(0.01)
                    async with sessions() as winner:
                        assert [op.id for op in await claim(
                            winner, worker_id="winner", limit=16, lease_seconds=180)] == [1]
                        if membership == "claim_finished":
                            assert await finish_operation(winner, 1, "winner", success=True) == "completed"
                # The losing statement began while the row was scheduled.
                # Its rank stays eligible, but LockRows sees the winner's version.
                assert await asyncio.wait_for(stale_claim, 2) == []
                async with sessions() as session:
                    operation = await session.get(model, 1)
                    assert operation and operation.attempts == 1
                    assert operation.status == ("sent" if membership == "claim_finished" else "processing")
                    assert operation.lease_owner == (None if membership == "claim_finished" else "winner")
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", gate)
                if stale_claim and not stale_claim.done():
                    stale_claim.cancel()
                    await asyncio.gather(stale_claim, return_exceptions=True)
            return

        if membership in {"slow_pacing", "slow_pacing_burst"}:
            clock = now

            class AdmissionClock:
                @classmethod
                def now(cls, tz: Any = None) -> datetime:
                    return clock

            async def slow_send(*_args: Any, **_kwargs: Any) -> None:
                nonlocal clock
                clock = now + timedelta(seconds=2)

            expires = now + timedelta(seconds=2.5)
            async with sessions() as session, session.begin():
                flow = await session.get(FlowDelivery, 1)
                assert flow
                flow.target_expires_at = expires
                session.add(DeliveryOperation(id=2, flow_delivery_id=1, step_id=1, position=1,
                    operation_type="text", status="scheduled", due_at=now, depends_on_operation_id=1))
            monkeypatch.setattr(delivery_worker, "session_factory", sessions)
            monkeypatch.setattr(delivery_worker, "datetime", AdmissionClock)
            monkeypatch.setattr(delivery_worker, "send_delivery_operation", slow_send)
            await delivery_worker._process_operation(
                1, "finisher", SimpleNamespace(max_attempts=3, flow_scenarios_enabled=False,
                    chat_rate_limit_per_second=5 if membership == "slow_pacing_burst" else 1),  # type: ignore[arg-type]
                SimpleNamespace(acquire=AsyncMock(return_value=True)), object(), object(),  # type: ignore[arg-type]
            )
            async with sessions() as session:
                second = await session.get(DeliveryOperation, 2)
                expected = now if membership == "slow_pacing_burst" else now + timedelta(seconds=1)
                assert second and second.due_at == expected
                assert second.due_at < clock < expires
            return

        if membership == "pacing":
            later = now + timedelta(seconds=60)
            async with sessions() as session, session.begin():
                session.add_all([DeliveryOperation(id=2, flow_delivery_id=1, step_id=1, position=1,
                    operation_type="text", status="scheduled", due_at=now, depends_on_operation_id=1),
                    DeliveryOperation(id=3, flow_delivery_id=1, step_id=1, position=2,
                    operation_type="text", status="scheduled", due_at=later, depends_on_operation_id=2)])
            next_due = now + timedelta(seconds=10)
            async with sessions() as session:
                assert await finish_operation(session, 1, "finisher", success=True, next_due_at=next_due) is None
                second = await session.get(DeliveryOperation, 2)
                assert second and second.due_at == next_due
                await session.rollback()
                assert await claim_operation_batch(session, worker_id="next", limit=16, lease_seconds=180) == []
                operation = await session.get(DeliveryOperation, 2)
                assert operation
                operation.due_at = now - timedelta(seconds=1)
                await session.commit()
                items = await claim_operation_batch(session, worker_id="next", limit=16, lease_seconds=180)
                assert [item.id for item in items] == [2]
                assert await finish_operation(session, 2, "next", success=True, next_due_at=next_due) is None
                third = await session.get(DeliveryOperation, 3)
                assert third
                await session.refresh(third)
                assert third.due_at == later
            return

        if membership == "diagnostics":
            sending, respond = asyncio.Event(), asyncio.Event()

            async def unauthorized(*_args, **_kwargs):  # type: ignore[no-untyped-def]
                sending.set()
                await respond.wait()
                raise TelegramUnauthorizedError(method=SendMessage(chat_id=3, text="isolated"), message="Unauthorized")

            monkeypatch.setattr(delivery_worker, "session_factory", sessions)
            monkeypatch.setattr(delivery_worker, "send_delivery_operation", unauthorized)
            worker = asyncio.create_task(delivery_worker._process_operation(
                1, "finisher", SimpleNamespace(max_attempts=3, flow_scenarios_enabled=False),  # type: ignore[arg-type]
                SimpleNamespace(acquire=AsyncMock(return_value=True)), object(), object(),  # type: ignore[arg-type]
            ))
            listening = False
            try:
                await asyncio.wait_for(sending.wait(), 1)
                async with sessions() as member, member.begin():
                    assert await close_temporary_delivery(member, 1)
                    # A response can arrive after membership closed the window,
                    # while the membership transaction still holds operation locks.
                    event.listen(engine.sync_engine, "before_cursor_execute", observe)
                    listening = True
                    respond.set()
                    await asyncio.wait_for(attempted.wait(), 1)
                    await asyncio.wait_for(record_incident(
                        member, 1, "external_approval", channel_id=1, approver_id=99, delivery_id=1,
                    ), 1)
                await asyncio.wait_for(worker, 2)
                async with sessions() as session:
                    bot = await session.get(ManagedBot, 1)
                    operation = await session.get(DeliveryOperation, 1)
                    assert bot and set(bot.delivery_issues) == {"invalid_bot_token", "external_approval:1"}
                    assert operation and operation.status == "cancelled" and operation.lease_owner is None
            finally:
                if listening:
                    event.remove(engine.sync_engine, "before_cursor_execute", observe)
                if not worker.done():
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
            return

        async def cancel() -> None:
            async with sessions() as session:
                if membership:
                    assert await close_temporary_delivery(session, 1)
                    await session.commit()
                else:
                    assert await cancel_delivery_operations(session, 1, reason="isolated") == "cancelled"

        task = None
        try:
            async with sessions() as blocker, blocker.begin():
                await blocker.scalar(select(DeliveryOperation.id).where(DeliveryOperation.id==1).with_for_update())
                event.listen(engine.sync_engine, "before_cursor_execute", observe)
                task = asyncio.create_task(cancel())
                await asyncio.wait_for(attempted.wait(), 1)
                # The finisher holds an operation. Cancellation must wait for
                # it without holding the flow needed by that same finisher.
                async with sessions() as finisher, finisher.begin():
                    assert await finisher.scalar(select(FlowDelivery.id).where(FlowDelivery.id==1)
                                                  .with_for_update(nowait=True)) == 1
            await asyncio.wait_for(task, 2)
            async with sessions() as session:
                operation = await session.get(DeliveryOperation, 1)
                flow = await session.get(FlowDelivery, 1)
                assert operation and operation.status == "cancelled" and operation.lease_owner is None
                assert flow and flow.status == "cancelled"
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", observe)
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
