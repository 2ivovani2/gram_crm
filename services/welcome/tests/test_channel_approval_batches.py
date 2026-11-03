"""Real PostgreSQL/retention-trigger tests; providers and traffic are never used."""
from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiogram.types import Update
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from gramly_welcome import db, owner_actions, owner_bot
from gramly_welcome.channel_approval import (
    APPROVAL_BATCH_SIZE,
    ApprovalConflict,
    apply_next_channel_approval_batch,
    set_channel_approval,
)
from gramly_welcome.models import (
    Base,
    Channel,
    ChannelApprovalBatch,
    Contact,
    DeliveryJob,
    FeatureFlag,
    JoinRequest,
    ManagedBot,
    Owner,
    OwnerAction,
    OwnerControlState,
    OwnerReply,
)

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="PostgreSQL required")


@pytest.fixture
async def store() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    assert DATABASE_URL
    schema = "approval_batch_" + uuid.uuid4().hex
    admin = create_async_engine(DATABASE_URL)
    async with admin.begin() as connection:
        await connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_async_engine(
        DATABASE_URL, pool_size=5, connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            for name in ("gramly_sync_delivery_job", "gramly_drop_pending_join_job"):
                definition = await connection.scalar(text(
                    f"SELECT pg_get_functiondef('public.{name}()'::regprocedure)"
                ))
                assert definition
                definition = definition.replace(
                    f"CREATE OR REPLACE FUNCTION public.{name}",
                    f"CREATE OR REPLACE FUNCTION {schema}.{name}", 1,
                )
                await connection.execute(text(definition))
            # Exactly the migrated production join-request trigger conditions.
            await connection.execute(text(
                "CREATE TRIGGER test_join_job AFTER INSERT OR UPDATE OF status,due_at ON join_request "
                "FOR EACH ROW WHEN (NEW.status <> 'pending') "
                f"EXECUTE FUNCTION {schema}.gramly_sync_delivery_job()"
            ))
            await connection.execute(text(
                "CREATE TRIGGER test_pending_join AFTER INSERT OR UPDATE OF status,due_at ON join_request "
                "FOR EACH ROW WHEN (NEW.status = 'pending') "
                f"EXECUTE FUNCTION {schema}.gramly_drop_pending_join_job()"
            ))
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session, session.begin():
            session.add(FeatureFlag(key="channel_approval", enabled=True, config={}))
        yield sessions
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        await admin.dispose()


async def seed(store: async_sessionmaker[AsyncSession], size: int) -> tuple[int, int, int]:
    async with store() as session, session.begin():
        owner = Owner(telegram_id=111)
        session.add(owner)
        await session.flush()
        bot = ManagedBot(
            owner_id=owner.id, public_id=uuid.uuid4(), telegram_id=222,
            username="synthetic_bot", display_name="Synthetic", token_ciphertext="not_a_token",
            webhook_secret="synthetic", path_secret="synthetic", is_active=True,
        )
        session.add(bot)
        await session.flush()
        channel = Channel(
            bot_id=bot.id, telegram_id=-333, title="Synthetic", connection_enabled=True,
            is_active=True, can_invite_users=True, auto_approve=False,
        )
        contacts = [Contact(bot_id=bot.id, telegram_id=1000 + n) for n in range(size)]
        session.add_all([channel, *contacts])
        await session.flush()
        now = datetime.now(UTC)
        session.add_all([
            JoinRequest(
                bot_id=bot.id, channel_id=channel.id, contact_id=c.id,
                telegram_update_id=n + 1, status="pending", created_at=now,
                message_window_expires_at=now + timedelta(minutes=5),
            ) for n, c in enumerate(contacts)
        ])
        return owner.id, bot.id, channel.id


async def policy(
    store: async_sessionmaker[AsyncSession], owner_id: int, channel_id: int,
    enabled: bool, *, include: bool = False, delay: int = 3600,
) -> int:
    async with store() as session, session.begin():
        channel = await session.get(Channel, channel_id)
        assert channel
        _, changed = await set_channel_approval(
            session, owner_id=owner_id, channel_id=channel_id, auto_approve=enabled,
            approval_delay_seconds=delay, revision=channel.approval_revision, include_pending=include,
        )
        locks = await session.scalar(text(
            "SELECT count(*) FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory'"
        ))
        assert locks is not None and locks <= APPROVAL_BATCH_SIZE
        return changed


async def consume(store: async_sessionmaker[AsyncSession]) -> bool:
    async with store() as session, session.begin():
        result = await apply_next_channel_approval_batch(session)
        locks = await session.scalar(text(
            "SELECT count(*) FROM pg_locks WHERE pid=pg_backend_pid() AND locktype='advisory'"
        ))
        assert locks is not None and locks <= APPROVAL_BATCH_SIZE
        return result


@pytest.mark.asyncio
async def test_large_backlog_is_atomic_bounded_and_preserves_delay_snapshot(
    store: async_sessionmaker[AsyncSession],
) -> None:
    owner, bot, channel = await seed(store, 250)
    assert await policy(store, owner, channel, True, include=True) == 100
    async with store() as session:
        task = await session.get(ChannelApprovalBatch, channel)
        assert task and task.delay_seconds == 3600 and task.auto_approve
        original = task.cutoff_id, task.requested_at, task.revision
    # Editing the channel's future delay cannot alter this task's snapshot.
    assert await policy(store, owner, channel, True, delay=30) == 0
    async with store() as session:
        task = await session.get(ChannelApprovalBatch, channel)
        assert task and (task.cutoff_id, task.requested_at, task.revision) == original
        assert task.delay_seconds == 3600
    assert await consume(store)
    assert await consume(store)
    assert not await consume(store)
    async with store() as session:
        assert await session.get(ChannelApprovalBatch, channel) is None
        rows = list(await session.scalars(select(JoinRequest).where(JoinRequest.bot_id == bot)))
        assert len(rows) == 250 and all(r.status == "scheduled" for r in rows)
        assert all(r.delay_snapshot_seconds == 3600 for r in rows)
        assert await session.scalar(select(func.count()).select_from(DeliveryJob)) == 250


@pytest.mark.asyncio
async def test_disable_fences_reenable_until_every_old_scheduled_row_is_demoted(
    store: async_sessionmaker[AsyncSession],
) -> None:
    owner, _, channel = await seed(store, 250)
    await policy(store, owner, channel, True, include=True)
    while await consume(store):
        pass
    assert await policy(store, owner, channel, False) == 100
    with pytest.raises(ApprovalConflict):
        await policy(store, owner, channel, True)
    assert await policy(store, owner, channel, False, delay=30) == 0
    async with store() as session:
        task = await session.get(ChannelApprovalBatch, channel)
        assert task and not task.auto_approve and task.delay_seconds == 3600
    while await consume(store):
        pass
    async with store() as session:
        assert await session.scalar(select(func.count()).select_from(JoinRequest).where(
            JoinRequest.status == "pending",
        )) == 250
        assert await session.scalar(select(func.count()).select_from(DeliveryJob)) == 0
    assert await policy(store, owner, channel, True) == 0  # only-new preserves manual backlog


@pytest.mark.asyncio
async def test_disable_cancels_pending_enable_and_repeat_include_is_rejected(
    store: async_sessionmaker[AsyncSession],
) -> None:
    owner, _, channel = await seed(store, 250)
    await policy(store, owner, channel, True, include=True)
    with pytest.raises(ApprovalConflict):
        await policy(store, owner, channel, True, include=True)
    assert await policy(store, owner, channel, False) == 100
    assert not await consume(store)
    async with store() as session:
        assert await session.get(ChannelApprovalBatch, channel) is None
        assert await session.scalar(select(func.count()).select_from(JoinRequest).where(
            JoinRequest.status == "pending",
        )) == 250


@pytest.mark.asyncio
async def test_rollback_discards_inline_changes_and_batch_intent(
    store: async_sessionmaker[AsyncSession],
) -> None:
    owner, _, channel = await seed(store, 250)
    async with store() as session:
        await set_channel_approval(session, owner_id=owner, channel_id=channel, auto_approve=True,
                                   approval_delay_seconds=0, revision=0, include_pending=True)
        await session.rollback()
    async with store() as session:
        row = await session.get(Channel, channel)
        assert row and not row.auto_approve and row.approval_revision == 0
        assert await session.get(ChannelApprovalBatch, channel) is None
        assert await session.scalar(select(func.count()).select_from(DeliveryJob)) == 0
        assert await session.scalar(select(func.count()).select_from(JoinRequest).where(
            JoinRequest.status == "pending",
        )) == 250


@pytest.mark.asyncio
async def test_locked_source_keeps_intent_until_row_can_be_updated(
    store: async_sessionmaker[AsyncSession],
) -> None:
    owner, _, channel = await seed(store, 1)
    async with store() as locked, locked.begin():
        await locked.scalar(select(JoinRequest).with_for_update())
        assert await policy(store, owner, channel, True, include=True) == 0
        async with store() as session:
            assert await session.get(ChannelApprovalBatch, channel) is not None
        assert not await consume(store)
    assert await consume(store)
    assert not await consume(store)


@pytest.mark.asyncio
async def test_worker_rollback_and_competing_worker_do_not_lose_remaining_work(
    store: async_sessionmaker[AsyncSession],
) -> None:
    owner, _, channel = await seed(store, 250)
    await policy(store, owner, channel, True, include=True)
    async with store() as session:
        assert await apply_next_channel_approval_batch(session)
        assert not await consume(store)  # bot/task lock is owned by the first transaction
        await session.rollback()
    async with store() as session:
        assert await session.scalar(select(func.count()).select_from(JoinRequest).where(
            JoinRequest.status == "scheduled",
        )) == 100
    while await consume(store):
        pass
    async with store() as session:
        assert await session.get(ChannelApprovalBatch, channel) is None
        assert await session.scalar(select(func.count()).select_from(JoinRequest).where(
            JoinRequest.status == "scheduled",
        )) == 250


@pytest.mark.asyncio
async def test_deleted_channel_cascades_batch_without_touching_other_channels(
    store: async_sessionmaker[AsyncSession],
) -> None:
    owner, _, channel = await seed(store, 250)
    await policy(store, owner, channel, True, include=True)
    async with store() as session, session.begin():
        await session.execute(delete(Channel).where(Channel.id == channel))
    async with store() as session:
        assert await session.get(ChannelApprovalBatch, channel) is None


@pytest.mark.asyncio
async def test_pause_keeps_task_and_reactivation_resumes_it(
    store: async_sessionmaker[AsyncSession],
) -> None:
    owner, bot_id, channel_id = await seed(store, 250)
    await policy(store, owner, channel_id, True, include=True)
    async with store() as session, session.begin():
        bot = await session.get(ManagedBot, bot_id)
        assert bot
        bot.is_active = False
    assert not await consume(store)
    async with store() as session, session.begin():
        assert await session.get(ChannelApprovalBatch, channel_id) is not None
        bot = await session.get(ManagedBot, bot_id)
        assert bot
        bot.is_active = True
        channel = await session.get(Channel, channel_id)
        assert channel
        channel.is_active = False
    assert not await consume(store)
    async with store() as session, session.begin():
        assert await session.get(ChannelApprovalBatch, channel_id) is not None
        channel = await session.get(Channel, channel_id)
        assert channel
        channel.is_active = True
    while await consume(store):
        pass
    async with store() as session:
        assert await session.get(ChannelApprovalBatch, channel_id) is None


@pytest.mark.asyncio
async def test_watermark_does_not_capture_later_manual_requests(
    store: async_sessionmaker[AsyncSession],
) -> None:
    owner, bot_id, channel_id = await seed(store, 250)
    await policy(store, owner, channel_id, True, include=True)
    async with store() as session, session.begin():
        contact = Contact(bot_id=bot_id, telegram_id=9999)
        session.add(contact)
        await session.flush()
        later = JoinRequest(bot_id=bot_id, channel_id=channel_id, contact_id=contact.id,
                            telegram_update_id=9999, status="pending")
        session.add(later)
        await session.flush()
        later_id = later.id
    while await consume(store):
        pass
    async with store() as session:
        loaded_later = await session.get(JoinRequest, later_id)
        assert loaded_later and loaded_later.status == "pending"
        assert await session.get(ChannelApprovalBatch, channel_id) is None


@pytest.mark.asyncio
async def test_locked_first_task_does_not_starve_other_channel(
    store: async_sessionmaker[AsyncSession],
) -> None:
    owner, bot_id, channel_id = await seed(store, 101)
    await policy(store, owner, channel_id, True, include=True)
    async with store() as session, session.begin():
        channel = Channel(bot_id=bot_id, telegram_id=-444, title="Other", connection_enabled=True,
                          is_active=True, can_invite_users=True)
        contacts = [Contact(bot_id=bot_id, telegram_id=2000 + n) for n in range(101)]
        session.add_all([channel, *contacts])
        await session.flush()
        second = channel.id
        session.add_all([JoinRequest(bot_id=bot_id, channel_id=second, contact_id=c.id,
                                     telegram_update_id=2000 + n, status="pending")
                         for n, c in enumerate(contacts)])
    await policy(store, owner, second, True, include=True)
    async with store() as locked, locked.begin():
        await locked.scalar(select(JoinRequest).where(
            JoinRequest.channel_id == channel_id, JoinRequest.status == "pending",
        ).with_for_update())
        assert await consume(store)
        async with store() as session:
            assert await session.get(ChannelApprovalBatch, channel_id) is not None
            assert await session.get(ChannelApprovalBatch, second) is None
    assert await consume(store)


@pytest.mark.asyncio
async def test_owner_action_commits_backlog_settings_task_and_reply_as_one_receipt(
    store: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id, _, channel_id = await seed(store, 250)
    # Keep the isolated test engine, with the production commit-as-flush subclass.
    sessions = async_sessionmaker(store.kw["bind"], class_=db.ApplicationSession, expire_on_commit=False)
    monkeypatch.setattr(owner_actions, "independent_session", sessions)
    calls = 0
    fail_after_flush = True

    async def feed(_bot: object, _update: Update) -> None:
        nonlocal calls
        calls += 1
        async with db.session_factory() as shared:
            assert shared is db.owner_transaction.get()
            await set_channel_approval(
                shared, owner_id=owner_id, channel_id=channel_id, auto_approve=True,
                approval_delay_seconds=3600, revision=0, include_pending=True,
            )
            await shared.commit()  # Existing service commits must only flush this unit of work.
        assert owner_actions.stage_screen({
            "chat_id": 111, "anchor": 44, "text": "Synthetic saved",
            "markup": {"inline_keyboard": []}, "storage_key": "ui",
        })
        if fail_after_flush:
            raise RuntimeError("synthetic failure after service flush")

    monkeypatch.setattr(owner_bot, "interface_bot", lambda: None)
    monkeypatch.setattr(owner_bot, "interface_dispatcher", lambda: SimpleNamespace(feed_update=feed, storage=None))
    payload = {
        "update_id": 6001,
        "message": {
            "message_id": 7001, "date": 1700000000,
            "chat": {"id": 111, "type": "private"},
            "from": {"id": 111, "is_bot": False, "first_name": "Synthetic"},
            "text": "/synthetic",
        },
    }
    with pytest.raises(RuntimeError, match="synthetic failure"):
        await owner_actions.run_owner_action(payload)
    async with store() as session:
        channel = await session.get(Channel, channel_id)
        assert channel and not channel.auto_approve and channel.approval_revision == 0
        assert await session.get(ChannelApprovalBatch, channel_id) is None
        assert await session.get(OwnerControlState, 111) is None
        assert await session.get(OwnerAction, 6001) is None
        assert await session.get(OwnerReply, 6001) is None
        assert await session.scalar(select(func.count()).select_from(JoinRequest).where(
            JoinRequest.status == "pending",
        )) == 250
        assert await session.scalar(select(func.count()).select_from(DeliveryJob)) == 0

    fail_after_flush = False
    assert await owner_actions.run_owner_action(payload) == "applied"
    async with store() as session:
        channel = await session.get(Channel, channel_id)
        task = await session.get(ChannelApprovalBatch, channel_id)
        receipt = await session.get(OwnerAction, 6001)
        reply = await session.get(OwnerReply, 6001)
        state = await session.get(OwnerControlState, 111)
        assert channel and channel.auto_approve and channel.approval_revision == 1
        assert task and task.auto_approve and task.delay_seconds == 3600
        snapshot = task.revision, task.cutoff_id, task.requested_at
        assert receipt and receipt.actor_id == 111 and receipt.outcome == "applied"
        assert reply and reply.status == "pending" and reply.payload["text"] == "Synthetic saved"
        assert state and reply.revision == state.revision == 1
        assert await session.scalar(select(func.count()).select_from(JoinRequest).where(
            JoinRequest.status == "scheduled",
        )) == 100
        assert await session.scalar(select(func.count()).select_from(DeliveryJob)) == 100

    assert await owner_actions.run_owner_action(payload) == "replay"
    assert calls == 2  # One rolled-back attempt, one applied attempt; replay never re-enters feed.
    async with store() as session:
        task = await session.get(ChannelApprovalBatch, channel_id)
        assert task and (task.revision, task.cutoff_id, task.requested_at) == snapshot
        assert await session.scalar(select(func.count()).select_from(ChannelApprovalBatch)) == 1
        assert await session.scalar(select(func.count()).select_from(OwnerAction)) == 1
        assert await session.scalar(select(func.count()).select_from(OwnerReply)) == 1
        assert await session.scalar(select(func.count()).select_from(JoinRequest).where(
            JoinRequest.status == "scheduled",
        )) == 100
        assert await session.scalar(select(func.count()).select_from(DeliveryJob)) == 100


@pytest.mark.asyncio
async def test_old_paused_tasks_cannot_hide_an_active_channel_after_candidate_limit(
    store: async_sessionmaker[AsyncSession],
) -> None:
    _, bot_id, active_id = await seed(store, 1)
    now = datetime.now(UTC)
    async with store() as session, session.begin():
        active = await session.get(Channel, active_id)
        assert active
        active.auto_approve = True
        cutoff = int(await session.scalar(select(func.max(JoinRequest.id))) or 0)
        paused = [Channel(
            bot_id=bot_id, telegram_id=-4000 - n, title="Paused synthetic",
            connection_enabled=True, is_active=False, auto_approve=True,
        ) for n in range(16)]
        session.add_all(paused)
        await session.flush()
        paused_ids = {channel.id for channel in paused}
        session.add_all([ChannelApprovalBatch(
            channel_id=channel.id, revision=1, auto_approve=True, delay_seconds=0,
            cutoff_id=cutoff, requested_at=now - timedelta(minutes=30),
        ) for channel in paused])
        session.add(ChannelApprovalBatch(
            channel_id=active_id, revision=1, auto_approve=True, delay_seconds=0,
            cutoff_id=cutoff, requested_at=now,
        ))
    assert await consume(store)
    async with store() as session:
        assert await session.get(ChannelApprovalBatch, active_id) is None
        assert set(await session.scalars(select(ChannelApprovalBatch.channel_id))) == paused_ids
        request = await session.scalar(select(JoinRequest))
        assert request and request.status == "scheduled"
        assert await session.scalar(select(func.count()).select_from(DeliveryJob)) == 1


@pytest.mark.asyncio
async def test_paused_batch_metrics_count_intent_without_false_actionable_age(
    store: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from gramly_welcome.metrics import OLDEST_PENDING_AGE, QUEUE_DEPTH
    from gramly_welcome.workers import owner as worker

    _, bot_id, channel_id = await seed(store, 1)
    async with store() as session, session.begin():
        bot = await session.get(ManagedBot, bot_id)
        assert bot
        bot.is_active = False
        channel = await session.get(Channel, channel_id)
        assert channel
        channel.auto_approve = True
        cutoff = int(await session.scalar(select(func.max(JoinRequest.id))) or 0)
        session.add(ChannelApprovalBatch(
            channel_id=channel_id, revision=1, auto_approve=True, delay_seconds=0,
            cutoff_id=cutoff, requested_at=datetime.now(UTC) - timedelta(hours=1),
        ))
    monkeypatch.setattr(worker, "independent_session", store)
    await worker.refresh_metrics()
    assert QUEUE_DEPTH.labels("approval_updates", "pending")._value.get() == 1
    assert QUEUE_DEPTH.labels("approval_updates", "actionable")._value.get() == 0
    assert OLDEST_PENDING_AGE.labels("approval_updates")._value.get() == 0
    async with store() as session, session.begin():
        bot = await session.get(ManagedBot, bot_id)
        assert bot
        bot.is_active = True
    await worker.refresh_metrics()
    assert QUEUE_DEPTH.labels("approval_updates", "pending")._value.get() == 1
    assert QUEUE_DEPTH.labels("approval_updates", "actionable")._value.get() == 1
    age = OLDEST_PENDING_AGE.labels("approval_updates")._value.get()
    assert age > 600
    # Dependency failure must preserve the last measurement instead of inventing zero.
    failed = AsyncMock()
    failed.__aenter__.return_value = failed
    failed.begin = MagicMock(return_value=failed)
    failed.execute.side_effect = TimeoutError()
    monkeypatch.setattr(worker, "independent_session", lambda: failed)
    with pytest.raises(TimeoutError):
        await worker.refresh_metrics()
    assert QUEUE_DEPTH.labels("approval_updates", "pending")._value.get() == 1
    assert QUEUE_DEPTH.labels("approval_updates", "actionable")._value.get() == 1
    assert OLDEST_PENDING_AGE.labels("approval_updates")._value.get() == age
