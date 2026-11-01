from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import db, scenario_service, scenarios
from gramly_welcome.config import get_settings
from gramly_welcome.content_service import DraftConflictError, publish_draft
from gramly_welcome.models import (
    Channel,
    ChannelMembership,
    Contact,
    ContentFlowVersion,
    ContentStep,
    DeliveryOperation,
    FlowDelivery,
    FlowExecutionState,
    FlowScenario,
    ManagedBot,
    Owner,
)

URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="PostgreSQL required")


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    assert URL
    engine = create_async_engine(URL, pool_size=5)
    sessions = async_sessionmaker(engine, class_=db.ApplicationSession, expire_on_commit=False)
    settings = get_settings().model_copy(update={"flow_scenarios_enabled": True, "owner_database_url": URL})
    for module in (scenarios, scenario_service):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    from gramly_welcome import flow_delivery

    monkeypatch.setattr(flow_delivery, "get_settings", lambda: settings)
    monkeypatch.setattr(scenarios, "owner_engine", lambda: engine)
    monkeypatch.setattr(db, "independent_session", sessions)
    monkeypatch.setattr(scenario_service, "rights_error", AsyncMock(return_value=""))
    suffix = uuid.uuid4().int % 1000000000
    async with sessions() as session, session.begin():
        owner = Owner(telegram_id=-suffix)
        other = Owner(telegram_id=-suffix - 3)
        session.add_all([owner, other])
        await session.flush()
        bot = ManagedBot(
            owner_id=owner.id,
            public_id=uuid.uuid4(),
            telegram_id=-suffix - 1,
            token_ciphertext="test",
            webhook_secret="test",
            path_secret="test",
            display_name="Scenario test",
        )
        session.add(bot)
        await session.flush()
        channel = Channel(
            bot_id=bot.id,
            telegram_id=-suffix - 2,
            title="Scenario channel",
            is_active=True,
            connection_enabled=True,
        )
        contact = Contact(bot_id=bot.id, telegram_id=suffix, bot_started=True, consent_status="active")
        session.add_all([channel, contact])
        await session.flush()
    data = SimpleNamespace(
        sessions=sessions, engine=engine, owner=owner, other=other, bot=bot, channel=channel, contact=contact
    )
    yield data
    async with sessions() as session, session.begin():
        await session.execute(delete(Owner).where(Owner.id.in_([owner.id, other.id])))
    await engine.dispose()


async def configured(store: Any, trigger: str, **kwargs: Any) -> FlowScenario:
    async with store.sessions() as session:
        item = await scenario_service.create_scenario(
            session,
            owner_id=store.owner.id,
            bot_id=store.bot.id,
            author_id=store.owner.telegram_id,
            name=trigger,
            trigger=trigger,
            channel_id=store.channel.id if trigger in {"joined", "join_request"} else None,
            **kwargs,
        )
        version = await session.scalar(
            select(ContentFlowVersion).where(ContentFlowVersion.flow_id == item.flow_id)
        )
        step = await session.scalar(select(ContentStep).where(ContentStep.version_id == version.id))
        step.payload = {"type": "text", "text": trigger}
        await publish_draft(session, store.owner.id, version.id)
        await session.refresh(item)
        assert item.enabled
        return item


def message(store: Any, body: str = "hello") -> dict[str, Any]:
    return {"message": {"from": {"id": store.contact.telegram_id}, "chat": {"type": "private"}, "text": body}}


async def observe(store: Any, number: int, payload: dict[str, Any]) -> None:
    async with (
        scenarios.execution_lock(store.bot.id, store.contact.telegram_id),
        db.session_factory() as session,
        session.begin(),
    ):
        await scenarios.observe_event(session, store.bot.id, number, payload)


@pytest.mark.asyncio
async def test_new_event_creates_state_without_backfill_and_duplicate_switches_once(store: Any) -> None:
    await configured(store, "text")
    async with store.sessions() as session:
        assert await session.get(FlowExecutionState, (store.bot.id, store.contact.id)) is None
    await asyncio.gather(*(observe(store, 10, message(store)) for _ in range(3)))
    async with store.sessions() as session:
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        assert state.generation == 1 and state.phase == "running" and state.last_update_id == 10
        assert (
            await session.scalar(
                select(func.count()).select_from(FlowDelivery).where(FlowDelivery.bot_id == store.bot.id)
            )
            == 1
        )
        delivery = await session.get(FlowDelivery, state.active_delivery_id)
        assert delivery.channel_id is None and delivery.event_key.endswith(":1")
        assert delivery.version_id is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["running", "idle"])
@pytest.mark.parametrize("command", ["/stop", "/stop@ExampleBot"])
async def test_stop_command_does_not_stop_scenarios_or_timers(
    store: Any, phase: str, command: str
) -> None:
    await configured(store, "idle", idle_seconds=60)
    if phase == "running":
        await configured(store, "text")
    await observe(store, 1, message(store))
    async with store.sessions() as session:
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        delivery_id, generation, due_at = state.active_delivery_id, state.generation, state.idle_due_at
        assert state.phase == phase
    await observe(store, 2, message(store, command))
    async with store.sessions() as session:
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        assert state.phase == phase and state.generation == generation
        assert state.active_delivery_id == delivery_id
        if phase == "idle":
            assert state.idle_due_at is not None and due_at is not None
            assert state.idle_due_at >= due_at
        else:
            operation = await session.scalar(
                select(DeliveryOperation).where(DeliveryOperation.flow_delivery_id == delivery_id)
            )
            assert operation.status == "scheduled"


@pytest.mark.asyncio
async def test_new_trigger_cancels_claimed_old_steps_and_legacy_optout_blocks_later_events(store: Any) -> None:
    await configured(store, "text")
    await observe(store, 10, message(store))
    async with store.sessions() as session, session.begin():
        old = await session.scalar(
            select(DeliveryOperation).join(FlowDelivery).where(FlowDelivery.bot_id == store.bot.id)
        )
        old.status, old.lease_owner = "processing", "old-worker"
        old_id = old.id
    await observe(store, 11, message(store, "next"))
    async with store.sessions() as session:
        old = await session.get(DeliveryOperation, old_id)
        assert old.status == "cancelled" and old.lease_owner is None
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        assert state.generation == 2
    async with store.sessions() as session, session.begin():
        contact = await session.get(Contact, store.contact.id)
        contact.consent_status = "unsubscribed"
    await observe(store, 12, message(store))
    await observe(store, 13, message(store, "cannot restart"))
    async with store.sessions() as session:
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        assert state.phase == "stopped" and state.active_delivery_id is None and state.idle_due_at is None
        assert (
            await session.scalar(
                select(func.count())
                .select_from(DeliveryOperation)
                .join(FlowDelivery)
                .where(
                    FlowDelivery.bot_id == store.bot.id,
                    DeliveryOperation.status.in_(["scheduled", "processing", "retry"]),
                )
            )
            == 0
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat", [False, True])
async def test_durable_idle_due_rechecks_membership_and_repeats_after_full_interval(
    store: Any, repeat: bool
) -> None:
    await configured(store, "idle", idle_seconds=60, repeat=repeat)
    await observe(store, 10, message(store))
    async with store.sessions() as session, session.begin():
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        assert state.phase == "idle" and state.idle_due_at > datetime.now(UTC)
        state.idle_due_at = datetime.now(UTC) - timedelta(seconds=1)
    assert await scenarios.run_due_timers() == 1
    assert await scenarios.run_due_timers() == 0
    async with store.sessions() as session, session.begin():
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        delivery = await session.get(FlowDelivery, state.active_delivery_id)
        delivery.status, delivery.completed_at = "completed", datetime.now(UTC)
        await scenarios.chain_finished(session, delivery, outcome="completed")
        assert state.phase == ("idle" if repeat else "paused")
        if repeat:
            assert state.idle_due_at >= datetime.now(UTC) + timedelta(seconds=59)
        else:
            assert state.idle_due_at is None
        assert state.active_delivery_id is None


@pytest.mark.asyncio
async def test_pending_join_resets_idle_but_only_real_membership_pauses_it(store: Any) -> None:
    await configured(store, "idle", idle_seconds=60)
    await observe(store, 10, message(store))
    payload = {
        "chat_join_request": {
            "from": {"id": store.contact.telegram_id},
            "chat": {"id": store.channel.telegram_id},
        }
    }
    await observe(store, 11, payload)
    async with store.sessions() as session, session.begin():
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        assert state.phase == "idle" and state.idle_due_at is not None
        session.add(
            ChannelMembership(
                channel_id=store.channel.id, contact_id=store.contact.id, status="active", last_update_id=12
            )
        )
    payload = {
        "chat_member": {
            "old_chat_member": {"status": "left"},
            "new_chat_member": {"status": "member", "user": {"id": store.contact.telegram_id}},
            "chat": {"id": store.channel.telegram_id},
        }
    }
    await observe(store, 12, payload)
    async with store.sessions() as session:
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        assert state.phase == "paused" and state.idle_due_at is None


@pytest.mark.asyncio
async def test_ownership_revision_unique_trigger_and_rights_loss(store: Any) -> None:
    item = await configured(store, "join_request")
    async with store.sessions() as session:
        with pytest.raises(LookupError):
            await scenario_service.owned_scenario(session, store.owner.id + 999999, item.id)
        with pytest.raises(DraftConflictError):
            await scenario_service.update_scenario(session, store.owner.id, item.id, 999, {"repeat": False})
        await session.rollback()
    async with store.sessions() as session:
        with pytest.raises(IntegrityError):
            await scenario_service.create_scenario(
                session,
                owner_id=store.owner.id,
                bot_id=store.bot.id,
                author_id=store.owner.telegram_id,
                name="duplicate",
                trigger="join_request",
                channel_id=store.channel.id,
            )
        await session.rollback()
    async with store.sessions() as session, session.begin():
        await scenarios.observe_bot_rights(
            session,
            store.bot.id,
            {
                "my_chat_member": {
                    "chat": {"id": store.channel.telegram_id},
                    "new_chat_member": {"status": "administrator", "can_invite_users": False},
                }
            },
        )
    async with store.sessions() as session:
        updated = await session.get(FlowScenario, item.id)
        assert not updated.enabled and "право" in updated.availability_error


@pytest.mark.asyncio
async def test_cancelled_actor_lock_does_not_leak_postgres_session_lock(store: Any) -> None:
    acquired, release = asyncio.Event(), asyncio.Event()

    async def held() -> None:
        async with scenarios.execution_lock(store.bot.id, store.contact.telegram_id):
            acquired.set()
            await release.wait()

    task = asyncio.create_task(held())
    await acquired.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with asyncio.timeout(2), scenarios.execution_lock(store.bot.id, store.contact.telegram_id):
        pass


@pytest.mark.asyncio
async def test_inactive_state_cleanup_preserves_timers_and_uses_new_epoch_on_return(store: Any) -> None:
    from gramly_welcome.retention_cleanup import prune_execution_states

    await configured(store, "idle", idle_seconds=60)
    await configured(store, "text")
    await observe(store, 1, message(store))
    async with store.sessions() as session, session.begin():
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        old_epoch = state.execution_epoch
        state.last_activity_at = datetime.now(UTC) - timedelta(days=4)
        assert await prune_execution_states(session, datetime.now(UTC)) == 0
    async with store.sessions() as session, session.begin():
        contact = await session.get(Contact, store.contact.id)
        contact.delivery_status = "dead"
    await observe(store, 2, message(store))
    async with store.sessions() as session, session.begin():
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        state.last_activity_at = datetime.now(UTC) - timedelta(days=4)
        await session.flush()
        assert await prune_execution_states(session, datetime.now(UTC)) == 1
        contact = await session.get(Contact, store.contact.id)
        contact.delivery_status = "unknown"
    await observe(store, 3, message(store))
    async with store.sessions() as session:
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        assert state.execution_epoch != old_epoch and state.phase == "running"
        assert (
            await session.scalar(
                select(func.count()).select_from(FlowDelivery).where(FlowDelivery.bot_id == store.bot.id)
            )
            == 2
        )


@pytest.mark.asyncio
async def test_person_who_never_started_bot_is_never_enrolled(store: Any) -> None:
    await configured(store, "text")
    async with store.sessions() as session, session.begin():
        contact = await session.get(Contact, store.contact.id)
        contact.bot_started = False
    await observe(store, 1, message(store))
    async with store.sessions() as session:
        assert await session.get(FlowExecutionState, (store.bot.id, store.contact.id)) is None
        assert (
            await session.scalar(
                select(func.count()).select_from(FlowDelivery).where(FlowDelivery.bot_id == store.bot.id)
            )
            == 0
        )


@pytest.mark.asyncio
async def test_event_waits_for_inflight_send_and_superseded_claim_cannot_send(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gramly_welcome.workers import delivery as worker

    settings = get_settings().model_copy(update={"flow_scenarios_enabled": True})
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    item = await configured(store, "text")
    async with store.sessions() as session, session.begin():
        version = await session.scalar(
            select(ContentFlowVersion).where(ContentFlowVersion.flow_id == item.flow_id)
        )
        session.add(
            ContentStep(version_id=version.id, position=1, payload={"type": "text", "text": "second"})
        )
    await observe(store, 1, message(store))
    async with store.sessions() as session, session.begin():
        operations = list(
            await session.scalars(
                select(DeliveryOperation)
                .join(FlowDelivery)
                .where(FlowDelivery.bot_id == store.bot.id)
                .order_by(DeliveryOperation.position)
            )
        )
        for operation in operations:
            operation.status, operation.lease_owner = "processing", "worker"
            operation.lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
        first, second = [operation.id for operation in operations]
    trace: list[str] = []
    started, release = asyncio.Event(), asyncio.Event()

    async def send(*args: Any) -> None:
        trace.append("send-start")
        started.set()
        await release.wait()
        trace.append("send-end")

    monkeypatch.setattr(worker, "send_delivery_operation", send)
    limiter: Any = SimpleNamespace(acquire=AsyncMock(return_value=True))
    unused: Any = None
    task = asyncio.create_task(worker._process_operation(first, "worker", settings, limiter, unused, unused))
    await asyncio.wait_for(started.wait(), 3)

    async def switch() -> None:
        await observe(store, 2, message(store, "new chain"))
        trace.append("switch-done")

    event = asyncio.create_task(switch())
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(event), 0.1)
    release.set()
    await asyncio.wait_for(asyncio.gather(task, event), 4)
    await worker._process_operation(second, "worker", settings, limiter, unused, unused)
    assert trace == ["send-start", "send-end", "switch-done"]
    async with store.sessions() as session:
        assert (await session.get(DeliveryOperation, first)).status == "sent"
        assert (await session.get(DeliveryOperation, second)).status == "cancelled"


@pytest.mark.asyncio
async def test_scenario_api_replays_writes_and_rejects_foreign_ids_and_stale_revision(store: Any) -> None:
    from fastapi import HTTPException

    from gramly_welcome.scenario_api import (
        ScenarioCreate,
        ScenarioUpdate,
        add_scenario,
        change_scenario,
        remove_scenario,
    )

    user: Any = SimpleNamespace(auth=SimpleNamespace(owner=store.owner))
    payload = ScenarioCreate(name="Text", trigger="text")
    async with store.sessions() as session:
        first = await add_scenario(store.bot.id, payload, user, session, "create-once")
    async with store.sessions() as session:
        replay = await add_scenario(store.bot.id, payload, user, session, "create-once")
        assert replay == first
        assert (
            await session.scalar(
                select(func.count()).select_from(FlowScenario).where(FlowScenario.bot_id == store.bot.id)
            )
            == 1
        )
    async with store.sessions() as session:
        changed = await change_scenario(
            first["id"],
            ScenarioUpdate(expected_revision=first["revision"], name="Renamed"),
            user,
            session,
            "rename-once",
        )
        assert changed["revision"] == first["revision"] + 1
    async with store.sessions() as session:
        with pytest.raises(HTTPException) as conflict:
            await change_scenario(
                first["id"],
                ScenarioUpdate(expected_revision=first["revision"], name="Stale"),
                user,
                session,
                "rename-stale",
            )
        assert conflict.value.status_code == 409
    outsider: Any = SimpleNamespace(auth=SimpleNamespace(owner=store.other))
    async with store.sessions() as session:
        with pytest.raises(HTTPException) as denied:
            await remove_scenario(
                first["id"],
                ScenarioUpdate(expected_revision=changed["revision"]),
                outsider,
                session,
                "foreign-remove",
            )
        assert denied.value.status_code == 404
    async with store.sessions() as session:
        result = await remove_scenario(
            first["id"], ScenarioUpdate(expected_revision=changed["revision"]), user, session, "remove-once"
        )
        assert result == {"removed": True}
    async with store.sessions() as session:
        assert (
            await remove_scenario(
                first["id"],
                ScenarioUpdate(expected_revision=changed["revision"]),
                user,
                session,
                "remove-once",
            )
            == result
        )


@pytest.mark.asyncio
async def test_bot_copy_keeps_scenario_content_but_never_copies_live_access_to_another_bot(
    store: Any,
) -> None:
    from gramly_welcome.content_service import clone_bot_configuration

    await configured(store, "text")
    await configured(store, "joined")
    async with store.sessions() as session:
        target = ManagedBot(
            owner_id=store.owner.id,
            public_id=uuid.uuid4(),
            telegram_id=store.bot.telegram_id - 100,
            token_ciphertext="test",
            webhook_secret="test",
            path_secret="test",
            display_name="Copy target",
        )
        session.add(target)
        await session.flush()
        result = await clone_bot_configuration(
            session,
            owner_id=store.owner.id,
            source_bot_id=store.bot.id,
            destination_bot_id=target.id,
            business_enabled=False,
        )
        assert result.flows == 2
        copies = list(await session.scalars(select(FlowScenario).where(FlowScenario.bot_id == target.id)))
        assert len(copies) == 2 and all(not config.enabled for config in copies)
        joined = next(config for config in copies if config.trigger == "joined")
        assert joined.channel_id is None and joined.availability_error
        assert all(config.channel_id != store.channel.id for config in copies)


@pytest.mark.asyncio
async def test_private_block_stops_timer_and_pending_chain(store: Any) -> None:
    from gramly_welcome.models import InboxEvent
    from gramly_welcome.processor import process_event

    await configured(store, "idle", idle_seconds=60)
    await observe(store, 1, message(store))
    payload = {
        "my_chat_member": {
            "chat": {"id": store.contact.telegram_id, "type": "private"},
            "new_chat_member": {"status": "kicked"},
        }
    }
    async with (
        scenarios.execution_lock(store.bot.id, store.contact.telegram_id),
        db.session_factory() as session,
        session.begin(),
    ):
        event = InboxEvent(
            bot_id=store.bot.id, update_id=2, source_key="test", payload=payload, status="processing"
        )
        await process_event(session, event)
        await scenarios.observe_event(session, store.bot.id, 2, payload)
    async with store.sessions() as session:
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        assert state.phase == "stopped" and state.idle_due_at is None


@pytest.mark.asyncio
async def test_callback_is_activity_not_a_new_text_trigger(store: Any) -> None:
    await configured(store, "idle", idle_seconds=60)
    await configured(store, "text")
    await observe(store, 1, message(store, "/start"))
    async with store.sessions() as session, session.begin():
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        state.idle_due_at = datetime.now(UTC) + timedelta(seconds=2)
    await observe(
        store,
        2,
        {
            "callback_query": {
                "from": {"id": store.contact.telegram_id},
                "message": {"chat": {"type": "private"}},
                "data": "some-button",
            }
        },
    )
    async with store.sessions() as session:
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        assert state.phase == "idle" and state.idle_due_at > datetime.now(UTC) + timedelta(seconds=59)
        assert (
            await session.scalar(
                select(func.count()).select_from(FlowDelivery).where(FlowDelivery.bot_id == store.bot.id)
            )
            == 0
        )


@pytest.mark.asyncio
async def test_enrolling_idle_on_new_activity_does_not_cancel_existing_main_delivery(store: Any) -> None:
    from gramly_welcome.content_service import ensure_default_welcome_flow, open_draft
    from gramly_welcome.flow_delivery import schedule_content_flow

    async with store.sessions() as session:
        flow = await ensure_default_welcome_flow(session, store.bot.id, store.owner.id)
        draft = await open_draft(session, store.owner.id, flow.id, store.owner.telegram_id)
        session.add(
            ContentStep(version_id=draft.id, position=0, payload={"type": "text", "text": "Current welcome"})
        )
        await publish_draft(session, store.owner.id, draft.id)
        delivery_id = await schedule_content_flow(
            session,
            bot=store.bot,
            channel_id=store.channel.id,
            contact_id=store.contact.id,
            event_key="existing-main",
        )
        await session.commit()
    await configured(store, "idle", idle_seconds=60)
    await observe(store, 1, message(store, "/start"))
    async with store.sessions() as session:
        state = await session.get(FlowExecutionState, (store.bot.id, store.contact.id))
        assert state.phase == "running" and state.active_delivery_id == delivery_id
        assert state.idle_due_at is None
        assert (await session.get(FlowDelivery, delivery_id)).status != "cancelled"
