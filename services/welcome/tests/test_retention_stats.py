from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from gramly_welcome import app_api, bot_deletion, owner_repository, processor
from gramly_welcome.advertising import record_ad_click
from gramly_welcome.models import (
    AdCreative,
    AdImpression,
    Base,
    BotDeletionJob,
    Channel,
    Contact,
    ContactRegistry,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    DeliveryHistoryDaily,
    DeliveryOperation,
    DeliveryOperationHistoryDaily,
    FlowDelivery,
    JobReceipt,
    LegacyHistoryDaily,
    ManagedBot,
    Owner,
)
from gramly_welcome.retention_stats import (
    backfill_contact_registry,
    contact_digest,
    contacts_ever_query,
    delivery_history,
    operation_history,
    register_contacts,
    registry_ready,
)

KEY = "stable-test-contact-key-32-bytes-minimum"
pytestmark = pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")


@pytest.fixture
async def retention_db() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    schema = "retention_stats_" + uuid.uuid4().hex
    url = os.environ["WELCOME_TEST_DATABASE_URL"]
    admin = create_async_engine(url)
    async with admin.begin() as connection:
        await connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}}, pool_size=5)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            trigger = await connection.scalar(text("SELECT to_regprocedure('public.gramly_sync_delivery_job()')::text"))
            if trigger:
                definition = await connection.scalar(text("SELECT pg_get_functiondef('public.gramly_sync_delivery_job()'::regprocedure)"))
                if "FROM job_receipt" in definition:
                    await connection.execute(text("CREATE TRIGGER retention_test_shadow AFTER INSERT OR UPDATE OR DELETE ON delivery_operation FOR EACH ROW EXECUTE FUNCTION public.gramly_sync_delivery_job()"))
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        await admin.dispose()


async def make_bot(session: AsyncSession) -> ManagedBot:
    owner = Owner(telegram_id=12345)
    session.add(owner)
    await session.flush()
    bot = ManagedBot(owner_id=owner.id, public_id=uuid.uuid4(), telegram_id=999,
                     username="registry_test", display_name="Test", token_ciphertext="test",
                     webhook_secret="test", path_secret="test", is_active=True)
    session.add(bot)
    await session.flush()
    return bot


@pytest.mark.asyncio
async def test_registry_atomic_concurrent_repeats_and_bot_reconnect(retention_db: async_sessionmaker[AsyncSession]) -> None:
    now = datetime.now(UTC)

    async def register() -> None:
        async with retention_db() as session, session.begin():
            await register_contacts(session, [(999, 123, now), (999, 123, now), (1000, 123, now)], KEY)

    await asyncio.gather(*(register() for _ in range(8)))
    async with retention_db() as session:
        assert await session.scalar(select(contacts_ever_query())) == 2
        assert await session.scalar(select(func.count()).select_from(ContactRegistry)) == 2
        assert not await registry_ready(session, KEY)
        # Database bot IDs are deliberately absent from the HMAC input.
        assert contact_digest(KEY, 999, 123) == contact_digest(KEY, 999, 123)
        assert contact_digest(KEY, 999, 123) != contact_digest(KEY, 1000, 123)
        with pytest.raises(ValueError, match="key changed"):
            await register_contacts(session, [(999, 123, now)], KEY + "rotated")
        await session.rollback()


@pytest.mark.asyncio
async def test_backfill_recreated_contact_never_grants_dialog_or_counts_twice(
    retention_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(processor, "get_settings", lambda: SimpleNamespace(contact_registry_hmac_key=KEY))
    async with retention_db() as session, session.begin():
        bot = await make_bot(session)
        session.add(Contact(bot_id=bot.id, telegram_id=123, first_seen_at=datetime.now(UTC)-timedelta(days=9)))
    async with retention_db() as session, session.begin():
        assert await backfill_contact_registry(session, KEY, limit=1) == 1
        assert not await registry_ready(session, KEY)
        assert await backfill_contact_registry(session, KEY, limit=1) == 0
        assert await registry_ready(session, KEY)
        await session.execute(delete(Contact))
        contact_id = await processor._upsert_contact(session, bot.id, {"id": 123})
        contact = await session.get(Contact, contact_id)
        assert contact is not None and not contact.bot_started
        assert contact.personal_dialog_started_at is None and contact.consent_status == "none"
        assert await session.scalar(select(contacts_ever_query())) == 1


@pytest.mark.asyncio
async def test_bot_deletion_registers_unseeded_contacts_in_same_transaction(
    retention_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bot_deletion, "independent_session", retention_db)
    monkeypatch.setattr(bot_deletion, "get_settings", lambda: SimpleNamespace(contact_registry_hmac_key=KEY))
    now = datetime.now(UTC)
    async with retention_db() as session, session.begin():
        bot = await make_bot(session)
        bot.is_active = False
        bot.deletion_requested_at = now
        session.add_all(Contact(bot_id=bot.id, telegram_id=i) for i in (123, 456, 789))
        session.add(BotDeletionJob(bot_id=bot.id, owner_id=bot.owner_id, username=bot.username,
                                  stage="database", status="pending", available_at=now))
    assert await bot_deletion.process_deletion()
    async with retention_db() as session, session.begin():
        assert await session.scalar(select(contacts_ever_query())) == 3
        assert await session.scalar(select(func.count()).select_from(Contact)) == 0
        await session.execute(text("UPDATE bot_deletion_job SET available_at=now()"))
    assert await bot_deletion.process_deletion()
    async with retention_db() as session, session.begin():
        assert await session.get(ManagedBot, bot.id) is None
        recreated = ManagedBot(owner_id=bot.owner_id, public_id=uuid.uuid4(), telegram_id=999,
                               username="registry_test", display_name="Test", token_ciphertext="test",
                               webhook_secret="test", path_secret="test", is_active=True)
        session.add(recreated)
        await session.flush()
        await register_contacts(session, [(recreated.telegram_id, 123, now)], KEY)
        assert await session.scalar(select(contacts_ever_query())) == 3


@pytest.mark.asyncio
async def test_archived_counts_minsk_boundaries_and_sent_links_survive(
    retention_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_api, "get_settings", lambda: SimpleNamespace(contact_registry_hmac_key=""))
    now = datetime(2026, 10, 7, 22, 15, tzinfo=UTC)
    day = now.astimezone(ZoneInfo("Europe/Minsk")).date()
    async with retention_db() as session, session.begin():
        bot = await make_bot(session)
        contact = Contact(bot_id=bot.id, telegram_id=123)
        channel = Channel(connection_enabled=True, bot_id=bot.id, telegram_id=-123, title="Test", is_active=True)
        flow = ContentFlow(bot_id=bot.id, name="Welcome", kind="welcome", is_active=True)
        session.add_all([contact, channel, flow])
        await session.flush()
        version = ContentFlowVersion(flow_id=flow.id, version=1, status="published", author_telegram_id=12345)
        session.add(version)
        await session.flush()
        step = ContentStep(version_id=version.id, position=0, payload={})
        session.add(step)
        await session.flush()
        delivery = FlowDelivery(bot_id=bot.id, channel_id=channel.id, contact_id=contact.id,
                                version_id=version.id, event_key="test", status="completed", created_at=now)
        creative = AdCreative(name="Test", text="Test", is_active=False)
        session.add_all([delivery, creative])
        await session.flush()
        operation = DeliveryOperation(flow_delivery_id=delivery.id, step_id=step.id, position=0,
                                      operation_type="text", payload={}, media=[], status="sent", due_at=now)
        session.add(operation)
        other_owner = Owner(telegram_id=54321)
        session.add(other_owner)
        await session.flush()
        other_bot = ManagedBot(owner_id=other_owner.id, public_id=uuid.uuid4(), telegram_id=998,
                               username="other_test", display_name="Other", token_ciphertext="test",
                               webhook_secret="test", path_secret="test", is_active=False)
        session.add(other_bot)
        await session.flush()
        session.add_all([
            DeliveryHistoryDaily(bot_id=other_bot.id, channel_id=channel.id, version_id=version.id,
                                 day=day, status="failed", kind="welcome", count=7),
            DeliveryOperationHistoryDaily(bot_id=other_bot.id, channel_id=channel.id,
                                          version_id=version.id, day=day, status="failed", count=9),
        ])
        await session.flush()
        token = uuid.uuid4()
        ad = AdImpression(public_token=token, creative_id=creative.id, owner_id=bot.owner_id,
                          bot_id=bot.id, channel_id=channel.id, contact_id=contact.id,
                          flow_delivery_id=delivery.id, operation_id=operation.id, status="sent",
                          destination_url="https://example.org/frozen", shown_at=now)
        session.add(ad)
    async with retention_db() as session, session.begin():
        # Match the old all-history join for each owner, including inactive bots.
        for helper in (delivery_history, operation_history):
            for owner_id in (bot.owner_id, other_owner.id):
                old = helper()
                expected = (await session.execute(select(old.c.status, func.sum(old.c.count))
                    .join(ManagedBot, ManagedBot.id == old.c.bot_id)
                    .where(ManagedBot.owner_id == owner_id).group_by(old.c.status))).all()
                scoped = helper(owner_id=owner_id)
                actual = (await session.execute(select(scoped.c.status, func.sum(scoped.c.count))
                    .group_by(scoped.c.status))).all()
                assert sorted(actual) == sorted(expected)
        h = delivery_history(since=datetime(2026, 10, 7, 21, tzinfo=UTC), until=now+timedelta(hours=1))
        assert (day, 1) in (await session.execute(select(h.c.day, h.c.count))).all()
        session.add(DeliveryHistoryDaily(bot_id=bot.id, channel_id=channel.id, version_id=version.id,
                                        day=day, status="completed", kind="welcome", count=1))
        session.add(DeliveryOperationHistoryDaily(bot_id=bot.id, channel_id=channel.id,
                                                 version_id=version.id, day=day, status="sent", count=1))
        session.add(JobReceipt(dedupe_key=f"delivery_operation:{operation.id}", source_kind="delivery_operation",
                               source_id=operation.id, expires_at=now+timedelta(days=180)))
        await session.flush()
        await session.execute(text("DELETE FROM delivery_job WHERE source_kind='delivery_operation' AND source_id=:id"), {"id": operation.id})
        await session.execute(text("UPDATE delivery_operation SET due_at=due_at WHERE id=:id"), {"id": operation.id})
        assert await session.scalar(text("SELECT count(*) FROM delivery_job WHERE source_kind='delivery_operation' AND source_id=:id"), {"id": operation.id}) == 0
        await session.execute(delete(DeliveryOperation).where(DeliveryOperation.id == operation.id))
        await session.execute(delete(FlowDelivery).where(FlowDelivery.id == delivery.id))
        await session.execute(delete(Contact).where(Contact.id == contact.id))
    async with retention_db() as session:
        h = delivery_history(until=datetime(2026, 10, 7, 21, tzinfo=UTC))
        assert await session.scalar(select(func.coalesce(func.sum(h.c.count), 0))) == 0
        user = cast(Any, SimpleNamespace(auth=SimpleNamespace(owner=SimpleNamespace(id=bot.owner_id))))
        summary = await app_api.dashboard(user, session)
        assert summary["deliveries"] == summary["delivered"] == 1
        assert summary["contacts"] == 0 and summary["contacts_ever"] is None
        statuses = await app_api.analytics(user, session)
        assert statuses["deliveries"] == {"completed": 1}
        assert statuses["operations"] == {"sent": 1}
        session.add_all([
            LegacyHistoryDaily(bot_id=bot.id, source_kind="greeting_delivery", day=day, status="sent", count=2),
            LegacyHistoryDaily(bot_id=bot.id, source_kind="join_request", day=day, status="failed", count=3),
            DeliveryOperationHistoryDaily(bot_id=bot.id, channel_id=channel.id, version_id=version.id,
                                          day=day, status="failed", count=2),
        ])
        await session.flush()
        bot_stats = await owner_repository.bot_statistics(session, bot.id)
        assert bot_stats["deliveries"] == bot_stats["delivered"] == 3
        assert bot_stats["join_requests"] == 3 and bot_stats["operation_errors"] == 2
        assert bot_stats["total"] == 0
        stored = await session.get(AdImpression, ad.id)
        assert stored is not None and stored.contact_id is None and stored.flow_delivery_id is None
        assert await record_ad_click(session, token) == "https://example.org/frozen"
        owned = await session.get(ManagedBot, bot.id)
        assert owned is not None
        owned.owner_id = other_owner.id
        await session.flush()
        for helper, expected_count in ((delivery_history, 8), (operation_history, 12)):
            old_owner = helper(owner_id=bot.owner_id)
            assert await session.scalar(select(func.coalesce(func.sum(old_owner.c.count), 0))) == 0
            new_owner = helper(owner_id=other_owner.id)
            assert await session.scalar(select(func.sum(new_owner.c.count))) == expected_count
