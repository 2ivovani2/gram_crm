from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import hello_capacity
from gramly_welcome.models import (
    Base,
    Channel,
    ClientMessage,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    DeliveryOperation,
    FlowDelivery,
    GreetingDelivery,
    InboxEvent,
    JoinRequest,
    JoinRequestActivation,
    ManagedBot,
    Owner,
    OwnerAction,
    OwnerReply,
)

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="PostgreSQL test database required")


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[async_sessionmaker[Any]]:
    assert DATABASE_URL
    schema = "hello_recovery_" + uuid.uuid4().hex
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(hello_capacity, "independent_session", sessions)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add(Owner(id=1, telegram_id=1))
            await session.flush()
            session.add(ManagedBot(id=1, owner_id=1, public_id=uuid.uuid4(), telegram_id=1,
                                   display_name="test", token_ciphertext="test", webhook_secret="test", path_secret="test"))
            await session.flush()
            session.add(Channel(connection_enabled=True, is_active=True, id=1, bot_id=1, telegram_id=1, title="test"))
            session.add(Contact(id=1, bot_id=1, telegram_id=1))
        yield sessions
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def test_due_owner_replies_pause_view_but_future_retries_and_uncertain_do_not(
    store: async_sessionmaker[Any],
) -> None:
    now = datetime.now(UTC)
    async with store() as session, session.begin():
        session.add(OwnerAction(update_id=1, actor_id=1))
        await session.flush()
        session.add(OwnerReply(update_id=1, actor_id=1, revision=1, payload={}, status="pending",
                               available_at=now - timedelta(seconds=10)))
    assert await hello_capacity.hello_is_delayed()
    async with store() as session, session.begin():
        await session.execute(update(OwnerReply).values(status="retry", available_at=now + timedelta(hours=1)))
    assert not await hello_capacity.hello_is_delayed()
    async with store() as session, session.begin():
        await session.execute(update(OwnerReply).values(status="sending", lease_expires_at=now - timedelta(seconds=10)))
    assert await hello_capacity.hello_is_delayed()
    async with store() as session, session.begin():
        await session.execute(update(OwnerReply).values(status="sending", lease_expires_at=now + timedelta(minutes=1)))
    assert not await hello_capacity.hello_is_delayed()
    async with store() as session, session.begin():
        await session.execute(update(OwnerReply).values(status="uncertain", lease_expires_at=now - timedelta(seconds=10)))
    assert not await hello_capacity.hello_is_delayed()


async def test_expired_client_inbox_lease_pauses_view_without_scheduler_hint(
    store: async_sessionmaker[Any],
) -> None:
    now = datetime.now(UTC)
    async with store() as session, session.begin():
        session.add(InboxEvent(bot_id=1, source_key="bot:1", update_id=1, payload={}, status="processing",
                               available_at=now, lease_expires_at=now - timedelta(seconds=10)))
    assert await hello_capacity.hello_is_delayed()
    async with store() as session, session.begin():
        await session.execute(update(InboxEvent).values(lease_expires_at=now + timedelta(minutes=1)))
    assert not await hello_capacity.hello_is_delayed()


@pytest.mark.parametrize("model", [ClientMessage, GreetingDelivery, JoinRequest, JoinRequestActivation, DeliveryOperation])
async def test_expired_delivery_leases_pause_view_but_active_leases_do_not(
    store: async_sessionmaker[Any], model: Any,
) -> None:
    now = datetime.now(UTC)
    async with store() as session, session.begin():
        common = {"id": 1, "bot_id": 1, "contact_id": 1, "status": "processing",
                  "due_at": now - timedelta(hours=1), "lease_expires_at": now - timedelta(seconds=10)}
        row: Any
        if model is ClientMessage:
            row = ClientMessage(**common)
        elif model is GreetingDelivery:
            row = GreetingDelivery(**common, channel_id=1, event_key="test")
        elif model is JoinRequest:
            row = JoinRequest(**common, channel_id=1, telegram_update_id=1)
        elif model is JoinRequestActivation:
            session.add(JoinRequest(id=1, bot_id=1, contact_id=1, channel_id=1, telegram_update_id=1,
                                    status="approved", due_at=now))
            await session.flush()
            row = JoinRequestActivation(**common, public_id=uuid.uuid4(), join_request_id=1,
                                        token_digest="test", expires_at=now + timedelta(minutes=1))
        else:
            session.add(ContentFlow(id=1, bot_id=1, name="test", kind="welcome"))
            await session.flush()
            session.add(ContentFlowVersion(id=1, flow_id=1, version=1, status="published", author_telegram_id=1))
            await session.flush()
            session.add(ContentStep(id=1, version_id=1, position=0))
            session.add(FlowDelivery(id=1, bot_id=1, contact_id=1, channel_id=1, version_id=1, event_key="test"))
            await session.flush()
            row = DeliveryOperation(id=1, flow_delivery_id=1, step_id=1, position=0, operation_type="text",
                                    status="processing", due_at=common["due_at"], lease_expires_at=common["lease_expires_at"])
        session.add(row)
    assert await hello_capacity.hello_is_delayed()
    async with store() as session, session.begin():
        await session.execute(update(model).values(lease_expires_at=now + timedelta(minutes=1)))
    assert not await hello_capacity.hello_is_delayed()
    async with store() as session, session.begin():
        await session.execute(update(model).values(lease_expires_at=now - timedelta(seconds=1)))
    # The original delivery time can be old while lease recovery is less than 5s old.
    assert not await hello_capacity.hello_is_delayed()


async def test_waiting_operation_dependency_is_not_hello_pressure(
    store: async_sessionmaker[Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gramly_welcome.metrics import OLDEST_PENDING_AGE, QUEUE_DEPTH
    from gramly_welcome.repository import queue_snapshot
    from gramly_welcome.workers import delivery

    async def metrics(expected: int) -> None:
        async with store() as session:
            count, _, age = (await queue_snapshot(session, include_owner=False))["content_operations"]
        await delivery.refresh_delivery_metrics()
        assert count == QUEUE_DEPTH.labels("delivery_operation", "actionable")._value.get() == expected
        measured_age = OLDEST_PENDING_AGE.labels("delivery_operation")._value.get()
        assert (age >= 10 and measured_age >= 10) if expected else age == measured_age == 0

    monkeypatch.setattr(delivery, "independent_session", store)
    now = datetime.now(UTC)
    async with store() as session, session.begin():
        session.add(ContentFlow(id=1, bot_id=1, name="test", kind="welcome"))
        await session.flush()
        session.add(ContentFlowVersion(id=1, flow_id=1, version=1, status="published", author_telegram_id=1))
        await session.flush()
        session.add(ContentStep(id=1, version_id=1, position=0))
        session.add(FlowDelivery(id=1, bot_id=1, contact_id=1, channel_id=1, version_id=1, event_key="test"))
        await session.flush()
        session.add(DeliveryOperation(id=1, flow_delivery_id=1, step_id=1, position=0,
                                     operation_type="text", status="scheduled", due_at=now + timedelta(hours=1)))
        await session.flush()
        session.add(DeliveryOperation(id=2, flow_delivery_id=1, step_id=1, position=1,
                                     operation_type="text", status="scheduled", due_at=now - timedelta(minutes=5),
                                     depends_on_operation_id=1, payload={"after_welcome_delay_seconds": 90}))
    assert not await hello_capacity.hello_is_delayed()
    await metrics(0)
    async with store() as session, session.begin():
        await session.execute(update(DeliveryOperation).where(DeliveryOperation.id == 1).values(status="sent", sent_at=now))
        # The success handler sets the frozen advertising timer; a future timer is not backlog.
        await session.execute(update(DeliveryOperation).where(DeliveryOperation.id == 2).values(due_at=now + timedelta(seconds=90)))
    assert not await hello_capacity.hello_is_delayed()
    await metrics(0)
    async with store() as session, session.begin():
        await session.execute(update(DeliveryOperation).where(DeliveryOperation.id == 2).values(due_at=now - timedelta(seconds=10)))
    assert await hello_capacity.hello_is_delayed()
    await metrics(1)
    async with store() as session, session.begin():
        await session.execute(update(DeliveryOperation).where(DeliveryOperation.id == 1).values(status="failed"))
    assert not await hello_capacity.hello_is_delayed()
    await metrics(0)
    async with store() as session, session.begin():
        await session.execute(update(DeliveryOperation).where(DeliveryOperation.id == 2).values(
            status="processing", lease_expires_at=now - timedelta(seconds=10)))
    # A genuinely expired worker lease remains pressure even with an unsent dependency.
    assert await hello_capacity.hello_is_delayed()
    await metrics(1)
    async with store() as session, session.begin():
        await session.execute(update(DeliveryOperation).where(DeliveryOperation.id == 2).values(
            lease_expires_at=now + timedelta(minutes=1)))
    await metrics(0)
    async with store() as session, session.begin():
        await session.execute(update(DeliveryOperation).where(DeliveryOperation.id == 2).values(
            status="retry", depends_on_operation_id=None, due_at=now - timedelta(seconds=10)))
    await metrics(1)
