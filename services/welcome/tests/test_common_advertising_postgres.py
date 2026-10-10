from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from gramly_welcome import admin_api, flow_delivery
from gramly_welcome.advertising import (
    AD_FLAG,
    AdvertisingStep,
    ad_statistics,
    record_ad_click,
    update_advertising_state,
)
from gramly_welcome.bot_transfer import transfer_bot
from gramly_welcome.config import Settings
from gramly_welcome.models import (
    AdCreative,
    AdImpression,
    Base,
    Channel,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    DeliveryOperation,
    FeatureFlag,
    FlowChannelAssignment,
    FlowDelivery,
    GreetingDelivery,
    ManagedBot,
    Owner,
    Plan,
    Subscription,
    WelcomeMessageVersion,
)

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="PostgreSQL test database required")


def spec(label: str) -> dict[str, Any]:
    return {"payload": {"type": "text", "text": label, "entities": []}, "attachments": [],
        "keyboard": {"kind": "inline", "rows": [[{"text": label, "action_type": "url",
            "value": "https://gramly.tech/" + label, "style": "default"},
            {"text": "Second", "action_type": "url", "value": "https://gramly.tech/second", "style": "default"}]]},
        "delay_after_seconds": 0}


@pytest.fixture
async def database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    assert DATABASE_URL
    schema = "common_ads_" + uuid.uuid4().hex
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        now = datetime.now(UTC)
        async with sessions() as session, session.begin():
            session.add_all([Owner(id=1, telegram_id=1),
                *[Plan(id=i, slug=slug, display_name=slug, max_bots=100, max_channels=100,
                    monthly_delivery_operations=10000, media_storage_bytes=100000,
                    entitlements={"ad_free": slug == "business"}) for i, slug in enumerate(("free", "business"), 1)],
                AdCreative(id=1, name="one", text="one", entities=[], spec=spec("one")),
                AdCreative(id=2, name="two", text="two", entities=[], spec=spec("two")),
                FeatureFlag(key=AD_FLAG, enabled=True, config={"creative_id": 1, "revision": 0})])
            await session.flush()
            session.add(ManagedBot(id=1, public_id=uuid.uuid4(), owner_id=1, telegram_id=10,
                display_name="Isolated", token_ciphertext="not-a-live-token", path_secret="isolated", webhook_secret="isolated"))
            await session.flush()
            session.add_all([Channel(connection_enabled=True, is_active=True, id=1, bot_id=1, telegram_id=-1, title="Isolated"),
                Contact(id=1, bot_id=1, telegram_id=20, bot_started=True, personal_dialog_started_at=now),
                ContentFlow(id=1, bot_id=1, name="Welcome", kind="welcome"),
                ContentFlow(id=2, bot_id=1, name="Farewell", kind="farewell")])
            await session.flush()
            session.add_all([ContentFlowVersion(id=i, flow_id=i, version=1, status="published", author_telegram_id=1)
                for i in (1, 2)])
            await session.flush()
            session.add_all([ContentStep(id=1, version_id=1, position=0, payload={"type": "text", "text": "client one"}),
                ContentStep(id=2, version_id=1, position=1, payload={"type": "text", "text": "client two"}),
                ContentStep(id=3, version_id=2, position=0, payload={"type": "text", "text": "farewell"})])
        yield sessions
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def schedule(sessions: Any, key: str = "join-request:test", **kwargs: Any) -> int:
    async with sessions() as session:
        bot = await session.get(ManagedBot, 1)
        assert bot
        delivery_id = await flow_delivery.schedule_content_flow(session, bot=bot, channel_id=1, contact_id=1,
            event_key=key, **kwargs)
        assert delivery_id
        await session.commit()
        return delivery_id


@pytest.mark.parametrize("kind,base_version", [("welcome", 1), ("farewell", 2)])
async def test_latest_publication_wins_matching_assignments_after_transfer(
    database: Any, kind: str, base_version: int,
) -> None:
    from gramly_welcome.content_service import publish_draft

    now = datetime.now(UTC)
    async with database() as session, session.begin():
        session.add(Owner(id=2, telegram_id=2))
        session.add(Channel(connection_enabled=True, is_active=True, id=2, bot_id=1, telegram_id=-2, title="Other"))
        session.add(ContentFlow(id=3, bot_id=1, name="Selected", kind=kind, assignment_mode="selected"))
        await session.flush()
        base = await session.get(ContentFlowVersion, base_version)
        assert base
        base.published_at = now - timedelta(days=2)
        base.first_delay_seconds = 10
        session.add(ContentFlowVersion(id=3, flow_id=3, version=1, status="published",
            author_telegram_id=1, published_at=now-timedelta(days=1), first_delay_seconds=20))
        session.add(FlowChannelAssignment(flow_id=3, channel_id=1))
        await session.flush()
        session.add(ContentStep(id=4, version_id=3, position=0, payload={"type":"text","text":"Specific"}))

    async def selected(channel_id: int, key: str, *, temporary: bool = False) -> tuple[int, int]:
        async with database() as session:
            bot = await session.get(ManagedBot, 1)
            assert bot
            timeline = await flow_delivery.assigned_content_flow_timeline(
                session, bot_id=1, channel_id=channel_id, kind=kind)
            delivery_id = await flow_delivery.schedule_content_flow(session, bot=bot,
                channel_id=channel_id, contact_id=1, event_key=key, kind=kind,
                target_chat_id=20 if temporary else None,
                target_expires_at=now+timedelta(minutes=5) if temporary else None)
            delivery = await session.get(FlowDelivery, delivery_id)
            assert delivery and timeline is not None
            await session.commit()
            return delivery.version_id, timeline

    assert await selected(1, "join-request:before") == (3, 20)
    async with database() as session:
        await transfer_bot(session, bot_id=1, target_owner_id=2, admin_username="test", reason="Test")
        session.add(ContentFlowVersion(id=4, flow_id=base_version, version=2, status="draft",
            author_telegram_id=2, first_delay_seconds=30))
        await session.flush()
        session.add(ContentStep(id=5, version_id=4, position=0, payload={"type":"text","text":"Latest general"}))
        await session.flush()
        await publish_draft(session, 2, 4)
    assert await selected(1, "join-request:general") == (4, 30)
    assert await selected(1, "join-request:general-temporary", temporary=True) == (4, 30)
    assert await selected(2, "join-request:other") == (4, 30)
    async with database() as session:
        assert await session.scalar(select(FlowDelivery.version_id).where(
            FlowDelivery.event_key == "join-request:before")) == 3
        session.add(ContentFlowVersion(id=5, flow_id=3, version=2, status="draft",
            author_telegram_id=2, first_delay_seconds=40))
        await session.flush()
        session.add(ContentStep(id=6, version_id=5, position=0, payload={"type":"text","text":"Latest specific"}))
        await session.flush()
        await publish_draft(session, 2, 5)
    assert await selected(1, "join-request:specific") == (5, 40)
    assert await selected(2, "join-request:unassigned") == (4, 30)


@pytest.mark.parametrize("media_count", [0, 3])
@pytest.mark.parametrize("plan", ["free", "business"])
@pytest.mark.parametrize("outcome", ["sent", "client_failed", "ad_failed", "ad_tail_failed", "ad_expired"])
async def test_order_and_customer_outcome(database: Any, plan: str, outcome: str, media_count: int) -> None:
    if plan == "business":
        async with database() as session, session.begin():
            session.add(Subscription(owner_id=1, plan_id=2, source="manual", status="active",
                starts_at=datetime.now(UTC)-timedelta(days=1), ends_at=datetime.now(UTC)+timedelta(days=1)))
    if media_count:
        async with database() as session, session.begin():
            creative = await session.get(AdCreative, 1)
            assert creative
            creative.spec = {**creative.spec, "attachments": [
                {"media_type": "photo", "storage_key": "catalog/uploads/" + str(i) * 64 + ".png", "payload": {}}
                for i in range(media_count)]}
    delivery_id = await schedule(database)
    async with database() as session:
        operations = list(await session.scalars(select(DeliveryOperation).order_by(DeliveryOperation.position)))
        assert [op.payload["text"] for op in operations[:2]] == ["client one", "client two"]
        assert [op.operation_type for op in operations[2:]] == (["media_group", "text"] if media_count else ["text"])
        assert sum(len(op.media) for op in operations[2:]) == media_count
        ad = await session.scalar(select(AdImpression))
        assert ad and ad.operation_id == operations[2].id
        preview = await flow_delivery.compile_preview_operations(session, [ContentStep(id=1, payload={"type":"text","text":"client"})])
        assert len(preview) == 1 and preview[0].payload["text"] == "client"
    for index in range(len(operations)):
        async with database() as session:
            claimed = await flow_delivery.claim_operation_batch(session, worker_id="test", limit=10, lease_seconds=30)
            assert [op.id for op in claimed] == [operations[index].id]
            context = await flow_delivery.load_operation_context(session, operations[index].id)
            assert context and context.is_ad == (index >= 2)
            if index >= 2:
                stats = (await ad_statistics(session))[1]["stats"]
                assert stats["processing"] == 1 and stats["sent"] == 0
        async with database() as session:
            if outcome == "ad_expired" and index == 2:
                assert await flow_delivery.cancel_delivery_operations(session, delivery_id, reason="join_request_window_expired") == "completed"
                break
            success = not ((outcome == "client_failed" and index == 1) or (outcome == "ad_failed" and index == 2) or
                           (outcome == "ad_tail_failed" and index == len(operations) - 1))
            await flow_delivery.finish_operation(session, operations[index].id, "test", success=success, error="synthetic" if not success else "")
            assert await flow_delivery.finish_operation(session, operations[index].id, "test", success=success) is None
        if not success:
            break
    async with database() as session:
        delivery = await session.get(FlowDelivery, delivery_id)
        impression = await session.scalar(select(AdImpression))
        assert delivery and impression
        assert delivery.status == ("partial" if outcome == "client_failed" else "completed")
        assert impression.status == {"sent":"sent", "client_failed":"cancelled", "ad_failed":"failed", "ad_tail_failed":"failed", "ad_expired":"cancelled"}[outcome]
        stats = (await ad_statistics(session))[1]["stats"]
        assert stats[impression.status] == 1 and stats["scheduled"] == 0


async def test_edit_switch_and_off_preserve_snapshots_and_links(database: Any) -> None:
    await schedule(database)
    async with database() as session, session.begin():
        creative = await session.get(AdCreative, 1)
        assert creative
        creative.spec, creative.revision = spec("edited"), 2
        await update_advertising_state(session, enabled=True, creative_id=2, expected_revision=0)
    await schedule(database, "join-request:second", target_chat_id=20,
        target_expires_at=datetime.now(UTC)+timedelta(minutes=5))
    async with database() as session, session.begin():
        await update_advertising_state(session, enabled=False, creative_id=2, expected_revision=1)
    third = await schedule(database, "join-request:third", target_chat_id=20,
        target_expires_at=datetime.now(UTC)+timedelta(minutes=5))
    async with database() as session:
        rows = list(await session.scalars(select(AdImpression).order_by(AdImpression.id)))
        assert [(row.creative_id, row.creative_revision) for row in rows] == [(1, 1), (2, 1)]
        assert await session.scalar(select(func.count(DeliveryOperation.id)).where(DeliveryOperation.flow_delivery_id == third)) == 2
        snapshots = list(await session.scalars(select(DeliveryOperation).where(DeliveryOperation.id.in_([row.operation_id for row in rows])).order_by(DeliveryOperation.id)))
        assert [op.payload["text"] for op in snapshots] == ["one", "two"]
        for row in rows:
            row.status = "sent"
        await session.commit()
        assert await record_ad_click(session, rows[0].public_token, 0) == "https://gramly.tech/one"
        assert await record_ad_click(session, rows[0].public_token, 1) == "https://gramly.tech/second"
        assert await record_ad_click(session, rows[0].public_token, 99) is None
        rows[0].destination_url = "https://gramly.tech/legacy"
        await session.commit()
        assert await record_ad_click(session, rows[0].public_token) == "https://gramly.tech/legacy"
        await session.refresh(rows[0])
        assert rows[0].click_count == 3 and rows[0].links[1]["clicks"] == 1


async def test_concurrent_selection_rejects_stale_admin(database: Any) -> None:
    async def configure(creative_id: int) -> str:
        async with database() as session:
            try:
                await update_advertising_state(session, enabled=True, creative_id=creative_id, expected_revision=0)
                await session.commit()
                return "saved"
            except ValueError as exc:
                await session.rollback()
                return str(exc)
    assert sorted(await asyncio.gather(configure(1), configure(2))) == ["conflict", "saved"]


async def test_legacy_only_and_farewell_correct_path(database: Any) -> None:
    async with database() as session, session.begin():
        await session.execute(text("DELETE FROM content_flow WHERE id=1"))
        await session.execute(text("SELECT setval(pg_get_serial_sequence('content_flow','id'), 10)"))
        await session.execute(text("SELECT setval(pg_get_serial_sequence('content_flow_version','id'), 10)"))
        await session.execute(text("SELECT setval(pg_get_serial_sequence('content_step','id'), 10)"))
        session.add(WelcomeMessageVersion(id=1, bot_id=1, version=1, author_telegram_id=1,
            payload={"type":"text", "text":"legacy client"}, is_active=True))
        await session.flush()
        session.add(GreetingDelivery(bot_id=1, channel_id=1, contact_id=1, version_id=1, event_key="old",
            status="scheduled", due_at=datetime.now(UTC)))
    await schedule(database, "chat-member:new")
    await schedule(database, "farewell:new", kind="farewell")
    async with database() as session:
        assert await session.scalar(select(func.count(AdImpression.id))) == 1
        assert await session.scalar(select(func.count(GreetingDelivery.id))) == 1
        assert await session.scalar(select(func.count(DeliveryOperation.id))) == 3


async def test_admin_conflict_and_old_toggle_blocked(database: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    admin = admin_api.AdminIdentity(username="synthetic", groups={"gramly-owners"})
    monkeypatch.setattr(admin_api, "_audit", AsyncMock())
    async with database() as session:
        saved = await admin_api.edit_creative(1, admin_api.CreativeInput(name="Updated", spec=AdvertisingStep.model_validate(spec("updated")), expected_revision=1), admin, session, Settings())
        assert saved["revision"] == 2
        with pytest.raises(HTTPException) as conflict:
            await admin_api.edit_creative(1, admin_api.CreativeInput(name="Stale", spec=AdvertisingStep.model_validate(spec("stale")), expected_revision=1), admin, session, Settings())
        assert conflict.value.status_code == 409
        await session.rollback()
        with pytest.raises(HTTPException) as old_toggle:
            await admin_api.set_resource_active("advertising", 2, admin_api.ActiveStateInput(is_active=True), admin, session)
        assert old_toggle.value.status_code == 409


@pytest.mark.parametrize("media_count", [0, 3])
@pytest.mark.parametrize("condition", ["ready", "blocked", "expired", "cancelled"])
async def test_worker_with_fake_telegram_never_sends_cancelled_ads(
    database: Any, monkeypatch: pytest.MonkeyPatch, condition: str, media_count: int,
) -> None:
    from types import SimpleNamespace

    from sqlalchemy import update

    from gramly_welcome.workers import delivery as worker
    if media_count:
        async with database() as session, session.begin():
            creative = await session.get(AdCreative, 1)
            assert creative
            creative.spec = {**creative.spec, "attachments": [
                {"media_type": "photo", "storage_key": "catalog/uploads/" + str(i) * 64 + ".png", "payload": {}}
                for i in range(media_count)]}
    delivery_id = await schedule(database, target_chat_id=20, target_expires_at=datetime.now(UTC)+timedelta(minutes=5))
    async with database() as session, session.begin():
        impression = await session.scalar(select(AdImpression))
        assert impression and impression.operation_id
        operation_id = impression.operation_id
        await session.execute(update(DeliveryOperation).where(DeliveryOperation.position < 2).values(status="sent"))
        if condition == "blocked":
            contact = await session.get(Contact, 1)
            assert contact
            contact.delivery_status = "dead"
        if condition == "expired":
            delivery = await session.get(FlowDelivery, delivery_id)
            assert delivery
            delivery.target_expires_at = datetime.now(UTC)-timedelta(seconds=1)
    async with database() as session:
        assert [op.id for op in await flow_delivery.claim_operation_batch(session, worker_id="synthetic", limit=10, lease_seconds=30)] == [operation_id]
        if condition == "cancelled":
            await flow_delivery.cancel_delivery_operations(session, delivery_id, reason="synthetic_cancel")
    fake_send = AsyncMock()
    monkeypatch.setattr(worker, "session_factory", database)
    monkeypatch.setattr(worker, "send_delivery_operation", fake_send)
    await worker._process_operation(operation_id, worker_id="synthetic", settings=Settings(),
        limiter=cast(Any, SimpleNamespace(acquire=AsyncMock(return_value=True))),
        storage=cast(Any, SimpleNamespace()), keyring=cast(Any, SimpleNamespace()))
    if media_count and condition == "ready":
        async with database() as session:
            await session.execute(update(DeliveryOperation).where(DeliveryOperation.status == "scheduled")
                .values(due_at=datetime.now(UTC)-timedelta(seconds=1)))
            await session.commit()
            tail = await flow_delivery.claim_operation_batch(session, worker_id="synthetic", limit=10, lease_seconds=30)
            assert len(tail) == 1
        await worker._process_operation(tail[0].id, worker_id="synthetic", settings=Settings(),
            limiter=cast(Any, SimpleNamespace(acquire=AsyncMock(return_value=True))),
            storage=cast(Any, SimpleNamespace()), keyring=cast(Any, SimpleNamespace()))
    assert fake_send.await_count == ((2 if media_count else 1) if condition == "ready" else 0)
    async with database() as session:
        assert (await session.get(FlowDelivery, delivery_id)).status == "completed"
        assert (await session.scalar(select(AdImpression))).status == ("sent" if condition == "ready" else "cancelled")


async def test_media_retry_only_claims_unfinished_part_and_snapshot_survives_edit(database: Any) -> None:
    async with database() as session, session.begin():
        creative = await session.get(AdCreative, 1)
        assert creative
        creative.spec = {**creative.spec, "attachments": [
            {"media_type": "photo", "storage_key": "catalog/uploads/" + str(i) * 64 + ".png", "payload": {}}
            for i in range(3)]}
    delivery_id = await schedule(database)
    async with database() as session:
        operations = list(await session.scalars(select(DeliveryOperation).order_by(DeliveryOperation.position)))
        media_snapshot = [item for op in operations for item in op.media]
        assert len(media_snapshot) == 3
        creative = await session.get(AdCreative, 1)
        assert creative
        creative.spec = spec("edited")
        await update_advertising_state(session, enabled=False, creative_id=2, expected_revision=0)
        await session.commit()
    for op in operations[:-1]:
        async with database() as session:
            assert [item.id for item in await flow_delivery.claim_operation_batch(session, worker_id="test", limit=10, lease_seconds=30)] == [op.id]
            await flow_delivery.finish_operation(session, op.id, "test", success=True)
    async with database() as session:
        last = operations[-1]
        assert [item.id for item in await flow_delivery.claim_operation_batch(session, worker_id="test", limit=10, lease_seconds=30)] == [last.id]
        await flow_delivery.defer_operation(session, last.id, "test", delay_seconds=1, error="telegram_429")
        stats = (await ad_statistics(session))[1]["stats"]
        assert stats["retry"] == 1 and stats["sent"] == 0
        impression = await session.scalar(select(AdImpression))
        assert impression and await record_ad_click(session, impression.public_token, 0) is None
        operation = await session.get(DeliveryOperation, last.id)
        assert operation
        operation.due_at = datetime.now(UTC)-timedelta(seconds=1)
        operation.lease_expires_at = datetime.now(UTC)-timedelta(seconds=1)
        await session.commit()
    async with database() as session:
        assert [item.id for item in await flow_delivery.claim_operation_batch(session, worker_id="recovered", limit=10, lease_seconds=30)] == [last.id]
        await flow_delivery.finish_operation(session, last.id, "recovered", success=True)
        assert await flow_delivery.finish_operation(session, last.id, "test", success=False) is None
        stats = (await ad_statistics(session))[1]["stats"]
        assert stats["sent"] == 1 and stats["retry"] == stats["cancelled"] == stats["failed"] == 0
        assert (await session.get(FlowDelivery, delivery_id)).status == "completed"
        assert await record_ad_click(session, impression.public_token, 0) == "https://gramly.tech/one"
        refreshed = list(await session.scalars(select(DeliveryOperation).order_by(DeliveryOperation.position)))
        assert [item for op in refreshed for item in op.media] == media_snapshot


@pytest.mark.parametrize("terminal", ["sent", "failed", "cancelled"])
async def test_terminal_advertisements_do_not_reaggregate_operation_histories(database: Any, terminal: str) -> None:
    from gramly_welcome.admin_dashboard_metrics import advertising_delivery_status

    await schedule(database)
    async with database() as session, session.begin():
        impression = await session.scalar(select(AdImpression))
        assert impression
        impression.status = terminal
    async with database() as session:
        calls, _status = advertising_delivery_status(true())
        assert await session.scalar(select(func.count()).select_from(calls)) == 0
        stats = (await ad_statistics(session))[1]["stats"]
        assert stats[terminal] == 1 and stats["scheduled"] == 0


async def test_completed_owner_milestone_deduplicates_deliveries_and_checks_channels(database: Any) -> None:
    from gramly_welcome.admin_dashboard_metrics import product_dashboard_metrics

    first = await schedule(database, "join-request:first-milestone")
    second = await schedule(database, "join-request:second-milestone")
    async with database() as session, session.begin():
        for delivery_id in (first, second):
            delivery = await session.get(FlowDelivery, delivery_id)
            assert delivery
            delivery.status = "completed"
    async with database() as session:
        now = datetime.now(UTC)
        data = await product_dashboard_metrics(session, as_of=now, since=now-timedelta(days=7))
        assert cast(dict[str, Any], data["activation_funnel"])["with_completed_delivery"] == 1
        channel = await session.get(Channel, 1)
        assert channel
        channel.is_active = False
        await session.flush()
        data = await product_dashboard_metrics(session, as_of=now, since=now-timedelta(days=7))
        assert cast(dict[str, Any], data["activation_funnel"])["with_completed_delivery"] == 0


async def test_archiving_preserves_admin_series_and_ad_links(database: Any) -> None:
    from gramly_welcome.dashboard_collect import period, sample
    from gramly_welcome.retention_cleanup import archive_batch

    delivery_id = await schedule(database, "join-request:retention-test")
    now = datetime.now(UTC)
    old = now - timedelta(days=8)
    async with database() as session, session.begin():
        flow = await session.get(FlowDelivery, delivery_id)
        assert flow
        flow.status = "completed"
        flow.created_at = old
        flow.completed_at = old
        operations = list(await session.scalars(select(DeliveryOperation)))
        for operation in operations:
            operation.status = "sent"
            operation.sent_at = old
        impression = await session.scalar(select(AdImpression))
        assert impression
        impression.status = "sent"
        impression.shown_at = old
        token = impression.public_token
    params = {"since": period(30, now), "until": now, "days": 30, "product": "hello"}
    async with database() as session:
        before = await sample(session, "hello", "usage", params)
        legacy_before = await sample(session, "hello", "legacy", params)
    # A failed batch rolls both the counts and raw deletion back.
    async with database() as session:
        assert await archive_batch(session, "operations", now) > 0
        await session.rollback()
    async with database() as session:
        assert (await sample(session, "hello", "usage", params))["series"] == before["series"]
        assert await session.scalar(select(func.count(DeliveryOperation.id))) == len(operations)
    for _ in range(len(operations) + 1):
        async with database() as session, session.begin():
            if not await archive_batch(session, "operations", now):
                break
    async with database() as session, session.begin():
        assert await archive_batch(session, "flows", now) > 0
    async with database() as session:
        after = await sample(session, "hello", "usage", params)
        legacy_after = await sample(session, "hello", "legacy", params)
        assert after["totals"] == before["totals"] and after["series"] == before["series"]
        assert legacy_after["deliveries"] == legacy_before["deliveries"]
        assert legacy_after["series"]["deliveries"] == legacy_before["series"]["deliveries"]
        assert legacy_after["activation_funnel"] == legacy_before["activation_funnel"]
        # The tracked URL still resolves after the chain no longer exists.
        assert await record_ad_click(session, token, 0) == "https://gramly.tech/one"
        replay = await flow_delivery.schedule_content_flow(session, bot=await session.get(ManagedBot, 1),
            channel_id=1, contact_id=1, event_key="join-request:retention-test")
        assert replay is None  # No removed ID may be assigned to a live foreign key.
        assert await session.scalar(select(func.count(FlowDelivery.id))) == 0


async def test_delay_starts_after_actual_client_completion_and_is_frozen(database: Any) -> None:
    async with database() as session, session.begin():
        creative = await session.get(AdCreative, 1)
        assert creative
        creative.spec = {**creative.spec, "delay_after_seconds": 90}
    delivery_id = await schedule(database)
    async with database() as session, session.begin():
        creative = await session.get(AdCreative, 1)
        assert creative
        creative.spec = {**creative.spec, "delay_after_seconds": 0}
        await update_advertising_state(session, enabled=False, creative_id=1, expected_revision=0)
    for index in range(2):
        async with database() as session:
            ops = await flow_delivery.claim_operation_batch(session, worker_id="test", limit=10, lease_seconds=30)
            assert len(ops) == 1
            if index == 1:
                await flow_delivery.defer_operation(session, ops[0].id, "test", delay_seconds=1, error="synthetic")
                async with session.begin():
                    op = await session.get(DeliveryOperation, ops[0].id)
                    assert op
                    op.due_at = datetime.now(UTC)-timedelta(seconds=1)
                ops = await flow_delivery.claim_operation_batch(session, worker_id="test", limit=10, lease_seconds=30)
            await flow_delivery.finish_operation(session, ops[0].id, "test", success=True)
    async with database() as session:
        operations = list(await session.scalars(select(DeliveryOperation).where(
            DeliveryOperation.flow_delivery_id == delivery_id).order_by(DeliveryOperation.position)))
        client, ad = operations[1:3]
        assert client.sent_at
        assert ad.payload["after_welcome_delay_seconds"] == 90
        assert ad.due_at == client.sent_at + timedelta(seconds=90)
        assert await flow_delivery.finish_operation(session, client.id, "old-worker", success=True) is None
    async with database() as session:
        assert await flow_delivery.claim_operation_batch(session, worker_id="test", limit=10, lease_seconds=30) == []


async def test_broadcast_retry_skips_album_and_rejects_stale_checkpoint(database: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage

    from gramly_welcome.broadcasts import BroadcastContext, checkpoint_broadcast_operation
    from gramly_welcome.content_compiler import AttachmentSpec, compile_step
    from gramly_welcome.models import Broadcast, BroadcastRecipient
    from gramly_welcome.workers import delivery

    keyboard = {"kind": "inline", "rows": [[{"text": "Open", "action_type": "url", "value": "https://gramly.tech"}]]}
    operations = compile_step({"type": "text", "text": "Main"}, [AttachmentSpec("photo", f"synthetic/{i}") for i in range(5)], keyboard)
    async with database() as session, session.begin():
        session.add(Broadcast(id=1, owner_id=1, bot_id=1, name="Synthetic", content={}, status="running", idempotency_key="synthetic"))
        await session.flush()
        session.add(BroadcastRecipient(id=1, broadcast_id=1, contact_id=1, status="processing", attempts=1,
            lease_owner="test", lease_expires_at=datetime.now(UTC)+timedelta(minutes=1), due_at=datetime.now(UTC)))

    async def context(session: AsyncSession, recipient_id: int) -> BroadcastContext:
        recipient = await session.get(BroadcastRecipient, recipient_id)
        broadcast = await session.get(Broadcast, 1)
        bot = await session.get(ManagedBot, 1)
        contact = await session.get(Contact, 1)
        assert recipient and broadcast and bot and contact
        return BroadcastContext(recipient, broadcast, bot, contact, operations, True)

    class FakeBot:
        async def __aenter__(self) -> FakeBot:
            return self
        async def __aexit__(self, *_: Any) -> None:
            pass

    calls: list[str] = []
    async def send(_bot: Any, _chat: Any, kind: str, *_args: Any, **_kwargs: Any) -> None:
        calls.append(kind)
        if calls == ["media_group", "text"]:
            raise TelegramRetryAfter(method=SendMessage(chat_id=1, text="synthetic"), message="synthetic", retry_after=1)

    monkeypatch.setattr(delivery, "session_factory", database)
    monkeypatch.setattr(delivery, "load_broadcast_context", context)
    monkeypatch.setattr(delivery, "bot_client", lambda _token: FakeBot())
    monkeypatch.setattr(delivery, "send_compiled_operation", send)
    limiter = SimpleNamespace(acquire=AsyncMock(return_value=True), block_bot=AsyncMock())
    keyring = SimpleNamespace(decrypt=lambda _token: "synthetic")
    await delivery._process_broadcast_recipient(1, "test", settings=Settings(), limiter=cast(Any, limiter), keyring=cast(Any, keyring), storage=cast(Any, None))
    async with database() as session, session.begin():
        recipient = await session.get(BroadcastRecipient, 1)
        assert recipient and recipient.completed_operations == 1 and recipient.status == "retry"
        recipient.status, recipient.attempts = "processing", 2
        recipient.lease_owner = "test"
        recipient.lease_expires_at = datetime.now(UTC)+timedelta(minutes=1)
    async with database() as session:
        assert not await checkpoint_broadcast_operation(session, 1, "test", 1, 2)
    await delivery._process_broadcast_recipient(1, "test", settings=Settings(), limiter=cast(Any, limiter), keyring=cast(Any, keyring), storage=cast(Any, None))
    async with database() as session:
        recipient = await session.get(BroadcastRecipient, 1)
        assert recipient and recipient.completed_operations == 2 and recipient.status == "sent"
    assert calls == ["media_group", "text", "text"]
    assert operations[-1].payload["keyboard"] == keyboard
