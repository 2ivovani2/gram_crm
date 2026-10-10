from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import bot_deletion, owner_bot
from gramly_welcome.db import ApplicationSession
from gramly_welcome.models import (
    BotDeletionJob,
    Channel,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    DeliveryJob,
    DeliveryOperation,
    FlowDelivery,
    GreetingDelivery,
    JoinRequest,
    ManagedBot,
    Owner,
    OwnerNotification,
)

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="WELCOME_TEST_DATABASE_URL is not set")


@pytest.mark.asyncio
async def test_delete_is_durable_bounded_and_cleans_media_after_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert DATABASE_URL
    engine = create_async_engine(DATABASE_URL)
    sessions = async_sessionmaker(engine, class_=ApplicationSession, expire_on_commit=False)
    async with engine.begin() as connection:
        definition = await connection.scalar(text(
            "SELECT pg_get_functiondef('gramly_sync_delivery_job()'::regprocedure)"))
        predicate = 'source_kind=TG_TABLE_NAME::text COLLATE "default" AND source_id=OLD.id'
        assert predicate in str(definition)
        await connection.execute(text("SET LOCAL enable_seqscan = off"))
        # NAME retains C collation inside a trigger; a literal-text EXPLAIN
        # misses this regression. Explain the installed predicate in TG context.
        await connection.execute(text("CREATE TEMP TABLE gramly_cleanup_probe(id bigint) ON COMMIT DROP"))
        await connection.execute(text("CREATE TEMP TABLE gramly_cleanup_plans(line text) ON COMMIT DROP"))
        await connection.execute(text(f'''CREATE OR REPLACE FUNCTION pg_temp.gramly_cleanup_plan()
            RETURNS trigger LANGUAGE plpgsql AS $probe$
            DECLARE plan_line text;
            BEGIN
              FOR plan_line IN EXPLAIN UPDATE delivery_job SET status='cancelled'
                WHERE {predicate} LOOP
                INSERT INTO gramly_cleanup_plans VALUES (plan_line);
              END LOOP;
              RETURN OLD;
            END $probe$'''))
        await connection.execute(text('''CREATE TRIGGER probe AFTER DELETE ON gramly_cleanup_probe
            FOR EACH ROW EXECUTE FUNCTION pg_temp.gramly_cleanup_plan()'''))
        await connection.execute(text("INSERT INTO gramly_cleanup_probe VALUES (1)"))
        await connection.execute(text("DELETE FROM gramly_cleanup_probe"))
        plan = (await connection.execute(text("SELECT line FROM gramly_cleanup_plans"))).scalars().all()
        assert any("uq_delivery_job_source" in line for line in plan), plan
        assert not any("Seq Scan" in line for line in plan), plan
    monkeypatch.setattr(bot_deletion, "independent_session", sessions)
    monkeypatch.setattr(bot_deletion, "bot_media_keys", AsyncMock(return_value=["bots/test/photo"]))
    external = AsyncMock()
    monkeypatch.setattr(owner_bot, "remove_customer_webhook", external)
    removed_media: list[str] = []
    media_attempts = 0
    now = datetime.now(UTC)
    async with sessions() as session, session.begin():
        owner = Owner(telegram_id=-(uuid.uuid4().int % 1_000_000_000))
        session.add(owner)
        await session.flush()
        bot = ManagedBot(owner_id=owner.id, public_id=uuid.uuid4(), telegram_id=owner.telegram_id,
                         display_name="Deletion test", token_ciphertext="unused",
                         webhook_secret="unused", path_secret="unused")
        session.add(bot)
        await session.flush()
        owner_id, bot_id = owner.id, bot.id
        channel = Channel(connection_enabled=True, is_active=True, bot_id=bot_id, telegram_id=-100123, title="Test")
        flow = ContentFlow(bot_id=bot_id, name="Test", kind="welcome")
        contacts = [Contact(bot_id=bot_id, telegram_id=i) for i in range(501)]
        session.add_all([channel, flow, *contacts])
        await session.flush()
        version = ContentFlowVersion(flow_id=flow.id, version=1, status="published", author_telegram_id=owner.telegram_id)
        session.add(version)
        await session.flush()
        step = ContentStep(version_id=version.id, position=0, payload={})
        session.add(step)
        await session.flush()
        delivery = FlowDelivery(bot_id=bot_id, channel_id=channel.id, contact_id=contacts[0].id,
                                version_id=version.id, event_key="test")
        session.add(delivery)
        await session.flush()
        previous = None
        for i in range(3):
            operation = DeliveryOperation(flow_delivery_id=delivery.id, step_id=step.id, position=i,
                                          operation_type="text", due_at=now, depends_on_operation_id=previous)
            session.add(operation)
            await session.flush()
            previous = operation.id
        # More than one candidate slice, interleaved with empty deliveries.
        for i in range(61):
            extra = FlowDelivery(bot_id=bot_id, channel_id=channel.id, contact_id=contacts[0].id,
                                 version_id=version.id, event_key=f"extra-{i}")
            session.add(extra)
            await session.flush()
            if i % 3 == 0:
                continue
            previous = None
            for position in range(2):
                operation = DeliveryOperation(flow_delivery_id=extra.id, step_id=step.id,
                                              position=position, operation_type="text", due_at=now,
                                              depends_on_operation_id=previous)
                session.add(operation)
                await session.flush()
                previous = operation.id
        session.add(GreetingDelivery(bot_id=bot_id, channel_id=channel.id, contact_id=contacts[0].id, event_key="legacy", due_at=now))
        session.add(JoinRequest(bot_id=bot_id, channel_id=channel.id, contact_id=contacts[0].id, telegram_update_id=77, due_at=now))

    class Storage:
        def __init__(self, *_: object) -> None:
            pass

        async def delete_many(self, keys: list[str]) -> None:
            nonlocal media_attempts
            async with sessions() as session:
                assert await session.get(ManagedBot, bot_id) is None
                assert await session.scalar(select(func.count()).select_from(Contact).where(Contact.bot_id == bot_id)) == 0
            media_attempts += 1
            if media_attempts == 1:
                # Failed external cleanup must retain a durable retry after DB deletion.
                raise TimeoutError()
            removed_media.extend(keys)

    monkeypatch.setattr(bot_deletion, "ObjectStorage", Storage)
    try:
        # A rolled-back request must not disable the bot or invoke Telegram/S3.
        async with sessions() as session:
            await bot_deletion.request_bot_deletion(session, bot_id, owner_id)
            await session.rollback()
        async with sessions() as session:
            current = await session.get(ManagedBot, bot_id)
            assert current and current.is_active and current.deletion_requested_at is None
        external.assert_not_awaited()
        async with sessions() as session, session.begin():
            with pytest.raises(ValueError):
                await bot_deletion.request_bot_deletion(session, bot_id, owner_id + 999)
            first = await bot_deletion.request_bot_deletion(session, bot_id, owner_id)
            second = await bot_deletion.request_bot_deletion(session, bot_id, owner_id)
            assert first.id == second.id
            job_id = first.id
        # Recover a dead worker's lease before running the next bounded batch.
        async with sessions() as session, session.begin():
            await session.execute(update(BotDeletionJob).where(BotDeletionJob.id == job_id).values(
                status="processing", lease_owner="dead-worker", lease_expires_at=now - timedelta(seconds=1),
            ))
        contact_counts = []
        shadow_cancelled = False
        for _ in range(50):
            assert await bot_deletion.process_deletion()
            async with sessions() as session, session.begin():
                current_job = await session.get(BotDeletionJob, job_id)
                assert current_job
                shadow_cancelled |= bool(await session.scalar(select(DeliveryJob.id).where(
                    DeliveryJob.bot_id == bot_id, DeliveryJob.source_kind == "delivery_operation",
                    DeliveryJob.status == "cancelled").limit(1)))
                assert current_job.status != "failed", current_job.error
                if current_job.error:
                    assert current_job.stage == "media" and current_job.status == "retry"
                    assert current_job.media_keys == ["bots/test/photo"]
                contact_counts.append(int(await session.scalar(select(func.count()).select_from(Contact).where(Contact.bot_id == bot_id)) or 0))
                if current_job.status == "completed":
                    break
                current_job.available_at = now - timedelta(seconds=1)
        else:
            raise AssertionError("Cleanup did not complete")
        assert all(a - b <= bot_deletion.BATCH_SIZE for a, b in zip(contact_counts, contact_counts[1:], strict=False))
        assert shadow_cancelled
        assert removed_media == ["bots/test/photo"]
        assert media_attempts == 2
        external.assert_awaited_once()
        async with sessions() as session:
            assert await session.scalar(select(func.count()).select_from(DeliveryJob).where(DeliveryJob.bot_id == bot_id)) == 0
            assert await session.scalar(select(func.count()).select_from(OwnerNotification).where(OwnerNotification.owner_id == owner_id, OwnerNotification.kind == "bot_deletion")) == 1
        assert not await bot_deletion.process_deletion()
    finally:
        async with sessions() as session, session.begin():
            # Only this fixture's records are removed.
            for _name, statement in bot_deletion.deletion_batches(bot_id):
                await session.execute(statement)
            await session.execute(delete(ManagedBot).where(ManagedBot.id == bot_id))
            await session.execute(delete(Owner).where(Owner.id == owner_id))
        await engine.dispose()
