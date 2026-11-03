"""Synthetic notice scheduling on a dedicated disposable database; no Telegram/provider calls."""
import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_partners import buyer_notifications as notices
from gramly_partners.config import Settings
from gramly_partners.content_models import BundleAssignment, ContentCycle
from gramly_partners.crypto import TokenKeyring
from gramly_partners.models import (
    Base,
    CatalogItem,
    InboxEvent,
    ManagedBot,
    Media,
    Outbox,
    Owner,
    Program,
    ProgramAssignment,
)

NOW = datetime(2026, 11, 4, 12, tzinfo=UTC)
USER = 501


@pytest_asyncio.fixture
async def notices_db():
    url = os.environ.get("PARTNERS_TEST_DATABASE_URL", "")
    if url.rsplit("/", 1)[-1].split("?")[0] != "gramly_partners_notices_test":
        pytest.skip("Destructive fixture requires gramly_partners_notices_test")
    engine = create_async_engine(url, pool_size=4, max_overflow=0)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    keyring = TokenKeyring.parse(json.dumps({"1": Fernet.generate_key().decode()}))
    settings = Settings(database_url=url, payment_environment="test")
    async with sessions() as session, session.begin():
        session.add_all([Owner(id=1, telegram_id=101), Program(id=1, slug="circles", name="Кружки"),
                         Program(id=2, slug="other", name="Other")])
        await session.flush()
        session.add(ManagedBot(id=1, owner_id=1, telegram_id=10001, program_id=1, status="active"))
        await session.flush()
        session.add(ProgramAssignment(id=1, bot_id=1, program_id=1, started_at=NOW - timedelta(days=1)))
        session.add(Media(id="00000000-0000-0000-0000-000000000001", storage_key="synthetic/one",
                          size_bytes=4, uploaded_by="test"))
        await session.flush()
        session.add(CatalogItem(id=1, program_id=1, title="Synthetic bundle", state="published",
                                price_cents=500, media_id="00000000-0000-0000-0000-000000000001"))
        session.add(ContentCycle(id=1, instance_id=1, cycle_key="activation", boundary_at=NOW,
                                 target=1, assigned=1, status="complete"))
        await session.flush()
        session.add(BundleAssignment(instance_id=1, bundle_id=1, cycle_id=1, publication_version=1))
    yield sessions, settings, keyring
    await engine.dispose()


async def activity(env, at, *, text="/start", callback=None, chat_type="private", chat_id=USER,
                   actor=USER, source="client:1"):
    sessions, settings, _ = env
    update = {"message": {"chat": {"type": chat_type, "id": chat_id}, "from": {"id": actor}, "text": text}}
    if callback:
        update = {"callback_query": {"from": {"id": actor}, "data": callback, "message": update["message"]}}
    event = InboxEvent(bot_id=1, actor_telegram_id=actor, source_key=source, created_at=at)
    async with sessions() as session, session.begin():
        return await notices.record_activity(session, settings, await session.get(ManagedBot, 1),
                                             await session.get(ProgramAssignment, 1), event, update)


async def tick(env, at):
    with patch.object(notices, "utcnow", return_value=at):
        return await notices.tick(*env)


async def state(env):
    async with env[0]() as session:
        return await session.scalar(select(notices.BuyerNotificationState))


@pytest.mark.asyncio
async def test_180_second_boundary_reset_and_one_intent_per_generation(notices_db):
    await activity(notices_db, NOW)
    assert (await state(notices_db)).due_at == NOW + timedelta(seconds=180)
    assert not await tick(notices_db, NOW + timedelta(seconds=179))
    await activity(notices_db, NOW + timedelta(seconds=60), text="Каталог")
    assert not await tick(notices_db, NOW + timedelta(seconds=180))
    assert await tick(notices_db, NOW + timedelta(seconds=240))
    assert (await state(notices_db)).due_at is None
    assert not await tick(notices_db, NOW + timedelta(days=1))
    sessions, _, keyring = notices_db
    async with sessions() as session:
        row = await session.scalar(select(Outbox))
        payload = json.loads(keyring.decrypt(row.payload_ciphertext))
        assert row.notification_generation == 2
        assert payload["text"] == "Продолжим просмотр? 👀 Ваша подборка кружков ждёт."
        assert payload["reply_markup"]["inline_keyboard"] == [
            [{"text": "Открыть каталог", "callback_data": "buyer:catalog"}],
            [{"text": "Больше не напоминать", "callback_data": "notice:off"}],
        ]
        assert await notices.eligible(session, notices_db[1], row, payload)
    # Even reprocessing an already-consumed timer cannot duplicate its durable intent.
    async with sessions() as session, session.begin():
        (await session.get(notices.BuyerNotificationState, 1)).due_at = NOW
    assert await tick(notices_db, NOW + timedelta(days=1))
    async with sessions() as session:
        assert await session.scalar(select(func.count(Outbox.id))) == 1


@pytest.mark.asyncio
async def test_concurrent_activity_keeps_newest_time_and_concurrent_tick_sends_once(notices_db):
    await asyncio.gather(activity(notices_db, NOW), activity(notices_db, NOW + timedelta(seconds=1)))
    row = await state(notices_db)
    assert row.last_activity_at == NOW + timedelta(seconds=1)
    assert row.due_at == NOW + timedelta(seconds=181)
    results = await asyncio.gather(*(tick(notices_db, NOW + timedelta(seconds=181)) for _ in range(4)))
    assert sum(results) == 1
    async with notices_db[0]() as session:
        assert await session.scalar(select(func.count(Outbox.id))) == 1
    await activity(notices_db, NOW + timedelta(seconds=200))
    assert await tick(notices_db, NOW + timedelta(seconds=380))
    async with notices_db[0]() as session:
        assert await session.scalar(select(func.count(Outbox.id))) == 2


@pytest.mark.asyncio
async def test_opt_out_survives_start_until_explicit_reenable(notices_db):
    assert await activity(notices_db, NOW, text="/stop@synthetic_bot") == "off"
    await activity(notices_db, NOW + timedelta(seconds=1))
    assert (await state(notices_db)).opted_out
    assert not await tick(notices_db, NOW + timedelta(days=1))
    assert await activity(notices_db, NOW + timedelta(seconds=2), callback="notice:on") == "on"
    assert not (await state(notices_db)).opted_out
    assert await activity(notices_db, NOW + timedelta(seconds=3), callback="notice:off") == "off"
    assert (await state(notices_db)).due_at is None
    assert await activity(notices_db, NOW + timedelta(seconds=4), text="/notifications") == "on"
    assert await tick(notices_db, NOW + timedelta(seconds=184))


@pytest.mark.asyncio
async def test_old_duplicate_and_blank_activity_do_not_rewind_or_crash(notices_db):
    await activity(notices_db, NOW + timedelta(seconds=20), text="   ")
    before = await state(notices_db)
    await activity(notices_db, NOW)
    await activity(notices_db, NOW + timedelta(seconds=20))
    after = await state(notices_db)
    assert (after.generation, after.last_activity_at, after.due_at) == (
        before.generation, before.last_activity_at, before.due_at)


@pytest.mark.asyncio
async def test_notifications_off_and_old_enable_cannot_reverse_opt_out(notices_db):
    assert await activity(notices_db, NOW, text="/notifications on") == "on"
    assert await activity(notices_db, NOW + timedelta(seconds=2), text="/notifications off") == "off"
    await activity(notices_db, NOW + timedelta(seconds=1), text="/notifications on")
    await activity(notices_db, NOW + timedelta(seconds=2), text="/notifications")
    assert (await state(notices_db)).opted_out
    assert (await state(notices_db)).due_at is None
    assert await activity(notices_db, NOW + timedelta(seconds=3), text="/notifications") == "on"


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{"chat_type": "group"}, {"chat_id": 999}, {"actor": -1},
                                    {"actor": True}, {"source": "owner"}])
async def test_activity_requires_private_bound_client_actor(notices_db, kwargs):
    await activity(notices_db, NOW, **kwargs)
    assert await state(notices_db) is None


@pytest.mark.asyncio
async def test_no_content_consumes_timer_without_polling_until_new_activity(notices_db):
    async with notices_db[0]() as session, session.begin():
        (await session.get(CatalogItem, 1)).state = "archived"
    await activity(notices_db, NOW)
    assert await tick(notices_db, NOW + timedelta(seconds=180))
    async with notices_db[0]() as session, session.begin():
        assert await session.scalar(select(func.count(Outbox.id))) == 0
        (await session.get(CatalogItem, 1)).state = "published"
    assert not await tick(notices_db, NOW + timedelta(days=1))
    await activity(notices_db, NOW + timedelta(days=1))
    assert await tick(notices_db, NOW + timedelta(days=1, seconds=180))


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_status", ["pending", "processing"])
async def test_pending_newer_inbound_blocks_then_new_activity_reschedules(notices_db, pending_status):
    await activity(notices_db, NOW)
    async with notices_db[0]() as session, session.begin():
        session.add(InboxEvent(bot_id=1, source_key="client:1", update_id=1, actor_telegram_id=USER,
                               payload_ciphertext="synthetic", status=pending_status,
                               created_at=NOW + timedelta(seconds=100)))
    assert await tick(notices_db, NOW + timedelta(seconds=180))
    async with notices_db[0]() as session, session.begin():
        assert await session.scalar(select(func.count(Outbox.id))) == 0
        (await session.get(InboxEvent, 1)).status = "done"
    await activity(notices_db, NOW + timedelta(seconds=100))
    assert await tick(notices_db, NOW + timedelta(seconds=280))


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["generation", "stop", "pending", "paused", "detached", "instance", "program",
                                   "realm", "archived", "republished", "revoked", "recipient", "payload"])
async def test_dispatch_rechecks_stale_intents(notices_db, change):
    await activity(notices_db, NOW)
    assert await tick(notices_db, NOW + timedelta(seconds=180))
    sessions, settings, keyring = notices_db
    async with sessions() as session:
        row = await session.scalar(select(Outbox))
        payload = json.loads(keyring.decrypt(row.payload_ciphertext))
        assert await notices.eligible(session, settings, row, payload)
        if change in {"generation", "stop"}:
            await activity(notices_db, NOW + timedelta(seconds=181), text="/stop" if change == "stop" else "/start")
        elif change == "pending":
            session.add(InboxEvent(bot_id=1, source_key="client:1", update_id=1, actor_telegram_id=USER,
                                   payload_ciphertext="synthetic", created_at=NOW + timedelta(seconds=181)))
        elif change in {"paused", "detached"}:
            (await session.get(ManagedBot, 1)).status = change
        elif change == "instance":
            (await session.get(ProgramAssignment, 1)).ended_at = NOW
            session.add(ProgramAssignment(id=2, bot_id=1, program_id=1))
        elif change == "program":
            (await session.get(ManagedBot, 1)).program_id = 2
        elif change == "realm":
            settings = settings.model_copy(update={"payment_environment": "live"})
        elif change == "archived":
            (await session.get(CatalogItem, 1)).state = "archived"
        elif change == "republished":
            (await session.get(CatalogItem, 1)).publication_version += 1
        elif change == "revoked":
            (await session.scalar(select(BundleAssignment))).revoked_at = NOW
        elif change == "recipient":
            row.chat_id = 999
        else:
            payload["chat_id"] = 999
        await session.flush()
        assert not await notices.eligible(session, settings, row, payload)


@pytest.mark.asyncio
async def test_other_actors_and_owner_events_do_not_block_notice(notices_db):
    await activity(notices_db, NOW)
    async with notices_db[0]() as session, session.begin():
        session.add_all([
            InboxEvent(bot_id=1, source_key="client:1", update_id=1, actor_telegram_id=999,
                       payload_ciphertext="synthetic", created_at=NOW + timedelta(seconds=1)),
            InboxEvent(source_key="owner", update_id=2, actor_telegram_id=USER,
                       payload_ciphertext="synthetic", created_at=NOW + timedelta(seconds=1)),
        ])
    assert await tick(notices_db, NOW + timedelta(seconds=180))
