from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome.channel_approval import (
    ApprovalConflict,
    approval_not_before,
    approval_settings,
    set_channel_approval,
)
from gramly_welcome.config import Settings
from gramly_welcome.crypto import TokenKeyring
from gramly_welcome.join_activation import grant_activation, load_activation_context
from gramly_welcome.models import (
    Channel,
    Contact,
    DeliveryJob,
    FeatureFlag,
    InboxEvent,
    JoinRequest,
    JoinRequestActivation,
    ManagedBot,
    Owner,
)
from gramly_welcome.processor import process_event
from gramly_welcome.rate_limit import TelegramRateLimiter
from gramly_welcome.workers import delivery


@pytest.mark.parametrize("delay", [0, 30, 300, 3600, 15552000])
def test_delay_starts_at_telegram_request_time(delay: int) -> None:
    origin = datetime(2026, 10, 2, tzinfo=UTC)
    assert approval_not_before(
        expires_at=origin + timedelta(minutes=5), created_at=origin + timedelta(seconds=20), delay=delay
    ) == origin + timedelta(seconds=delay)
    assert approval_not_before(expires_at=None, created_at=origin, delay=delay) == origin + timedelta(
        seconds=delay
    )


def test_flag_uses_legacy_policy_until_all_workers_are_upgraded() -> None:
    bot = ManagedBot(auto_approve=True, approval_delay_seconds=60)
    channel = Channel(connection_enabled=True, is_active=True, auto_approve=False, approval_delay_seconds=3600)
    assert approval_settings(bot, channel, enabled=False) == (True, 60)
    assert approval_settings(bot, channel, enabled=True) == (False, 3600)


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")
async def test_independent_channels_backlog_snapshot_permission_and_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    unique = uuid.uuid4().int % 1_000_000_000
    now = datetime.now(UTC)
    async with sessions() as session:
        flag = await session.get(FeatureFlag, "channel_approval")
        assert flag is not None
        original_flag = flag.enabled
        flag.enabled = True
        owner, other = Owner(telegram_id=7000000000 + unique), Owner(telegram_id=8000000000 + unique)
        session.add_all([owner, other])
        await session.flush()
        bot = ManagedBot(
            owner_id=owner.id,
            public_id=uuid.uuid4(),
            telegram_id=9000000000 + unique,
            display_name="Approval test",
            token_ciphertext="test",
            webhook_secret=uuid.uuid4().hex,
            path_secret=uuid.uuid4().hex,
            auto_approve=True,
            approval_delay_seconds=30,
        )
        session.add(bot)
        await session.flush()
        channels = [
            Channel(connection_enabled=True, is_active=True,
                bot_id=bot.id,
                telegram_id=-10000000000 - unique - i,
                title=f"Channel {i}",
                can_invite_users=True,
            )
            for i in range(3)
        ]
        contact = Contact(bot_id=bot.id, telegram_id=11000000000 + unique)
        session.add_all([*channels, contact])
        await session.commit()
        owner_id, other_id, bot_id, contact_id = owner.id, other.id, bot.id, contact.id
        ids = [c.id for c in channels]
        assert all(not c.auto_approve and c.approval_delay_seconds == 0 for c in channels)
        try:
            for channel_id, enabled, delay in zip(ids, [True, True, False], [0, 3600, 60], strict=True):
                await set_channel_approval(
                    session,
                    owner_id=owner_id,
                    channel_id=channel_id,
                    auto_approve=enabled,
                    approval_delay_seconds=delay,
                    revision=0,
                )
            await session.commit()
            # Real ingestion uses each channel policy, never the bot's 30-second setting.
            for i, c in enumerate(channels):
                await process_event(
                    session,
                    InboxEvent(
                        bot_id=bot.id,
                        update_id=40000 + unique + i,
                        payload={
                            "chat_join_request": {
                                "date": int(now.timestamp()),
                                "chat": {"id": c.telegram_id, "title": c.title, "type": "channel"},
                                "from": {"id": contact.telegram_id, "first_name": "Test"},
                                "user_chat_id": contact.telegram_id,
                            }
                        },
                    ),
                )
            await session.commit()
            requests = list(
                await session.scalars(
                    select(JoinRequest).where(JoinRequest.bot_id == bot_id).order_by(JoinRequest.channel_id)
                )
            )
            assert [r.status for r in requests] == ["scheduled", "scheduled", "pending"]
            assert [r.delay_snapshot_seconds for r in requests] == [0, 3600, 60]
            origin = datetime.fromtimestamp(int(now.timestamp()), UTC)
            assert requests[1].approval_not_before_at == origin + timedelta(hours=1)
            assert requests[1].due_at == requests[1].approval_not_before_at
            approval_job = await session.scalar(
                select(DeliveryJob).where(
                    DeliveryJob.source_kind == "join_request", DeliveryJob.source_id == requests[1].id
                )
            )
            assert approval_job is not None and approval_job.deadline_at is None
            hour_snapshot = requests[1].due_at
            request_ids = [r.id for r in requests]

            # Changing a delay doesn't move an already planned request.
            await set_channel_approval(
                session,
                owner_id=owner_id,
                channel_id=ids[1],
                auto_approve=True,
                approval_delay_seconds=30,
                revision=1,
            )
            await session.commit()
            await session.refresh(requests[1])
            assert requests[1].due_at == hour_snapshot and requests[1].delay_snapshot_seconds == 3600
            with pytest.raises(ApprovalConflict):
                await set_channel_approval(
                    session,
                    owner_id=owner_id,
                    channel_id=ids[1],
                    auto_approve=False,
                    approval_delay_seconds=30,
                    revision=1,
                )
            await session.rollback()
            with pytest.raises(LookupError):
                await set_channel_approval(
                    session,
                    owner_id=other_id,
                    channel_id=ids[1],
                    auto_approve=True,
                    approval_delay_seconds=0,
                    revision=2,
                )
            await session.rollback()

            # Only-new leaves manual backlog untouched; explicitly including it snapshots original time.
            await set_channel_approval(
                session,
                owner_id=owner_id,
                channel_id=ids[2],
                auto_approve=True,
                approval_delay_seconds=3600,
                revision=1,
            )
            await session.commit()
            await session.refresh(requests[2])
            assert requests[2].status == "pending"
            _, changed = await set_channel_approval(
                session,
                owner_id=owner_id,
                channel_id=ids[2],
                auto_approve=True,
                approval_delay_seconds=3600,
                revision=2,
                include_pending=True,
            )
            await session.commit()
            await session.refresh(requests[2])
            assert changed == 1 and requests[2].due_at == hour_snapshot
            # Permission confirmation cannot bypass the immutable delay.
            activation = JoinRequestActivation(
                join_request_id=request_ids[1],
                bot_id=bot_id,
                contact_id=contact_id,
                public_id=uuid.uuid4(),
                token_digest="test",
                status="pending",
                expires_at=now + timedelta(days=1),
                due_at=now,
            )
            session.add(activation)
            await session.commit()
            from gramly_welcome import join_activation

            monkeypatch.setattr(join_activation, "schedule_content_flow", AsyncMock(return_value=None))
            context = await load_activation_context(session, activation_id=activation.id, for_update=True)
            assert context is not None
            await grant_activation(session, context=context, event_key="test", now=now)
            await session.commit()
            await session.refresh(requests[1])
            assert requests[1].due_at == hour_snapshot

            # Worker refuses an early claim and does not send before the snapshot.
            requests[1].status = "processing"
            requests[1].lease_owner = "test-worker"
            requests[1].lease_expires_at = now + timedelta(minutes=1)
            requests[1].due_at = now
            await session.commit()
            monkeypatch.setattr(delivery, "session_factory", sessions)
            approve = AsyncMock()
            monkeypatch.setattr(delivery, "approve_join_request", approve)
            await delivery._process_join_request(
                request_ids[1],
                "test-worker",
                Settings(),
                cast(TelegramRateLimiter, SimpleNamespace(acquire=AsyncMock(return_value=True))),
                cast(TokenKeyring, SimpleNamespace()),
            )
            approve.assert_not_awaited()
            await session.refresh(requests[1])
            assert requests[1].status == "scheduled" and requests[1].due_at > now + timedelta(minutes=55)
            # Disabling one channel drops its jobs and leases, preserving the other queue.
            _, changed = await set_channel_approval(
                session,
                owner_id=owner_id,
                channel_id=ids[1],
                auto_approve=False,
                approval_delay_seconds=30,
                revision=2,
            )
            await session.commit()
            await session.refresh(requests[1])
            await session.refresh(requests[0])
            assert changed == 1 and requests[1].status == "pending" and requests[1].due_at is None
            assert requests[0].status == "scheduled"
            assert (
                await session.scalar(
                    select(DeliveryJob.id).where(
                        DeliveryJob.source_kind == "join_request", DeliveryJob.source_id == request_ids[1]
                    )
                )
                is None
            )
            assert (
                await session.scalar(
                    select(DeliveryJob.id).where(
                        DeliveryJob.source_kind == "join_request", DeliveryJob.source_id == request_ids[0]
                    )
                )
                is not None
            )
            channels[2].can_invite_users = False
            await session.commit()
            with pytest.raises(ValueError, match="право"):
                await set_channel_approval(
                    session,
                    owner_id=owner_id,
                    channel_id=ids[2],
                    auto_approve=True,
                    approval_delay_seconds=0,
                    revision=3,
                )
            await session.rollback()
            # Transfer revokes the old owner's access while retaining channel settings.
            bot = await session.get(ManagedBot, bot_id)
            assert bot is not None
            bot.owner_id = other_id
            await session.commit()
            with pytest.raises(LookupError):
                await set_channel_approval(
                    session,
                    owner_id=owner_id,
                    channel_id=ids[0],
                    auto_approve=False,
                    approval_delay_seconds=0,
                    revision=1,
                )
            await session.rollback()
            await set_channel_approval(
                session,
                owner_id=other_id,
                channel_id=ids[0],
                auto_approve=False,
                approval_delay_seconds=0,
                revision=1,
            )
            await session.commit()
            from fastapi import HTTPException

            from gramly_welcome.app_api import ChannelApprovalRequest, channel_approval

            user = SimpleNamespace(auth=SimpleNamespace(owner=SimpleNamespace(id=other_id)))
            payload = ChannelApprovalRequest(auto_approve=False, approval_delay_seconds=30, revision=2)
            key = uuid.uuid4().hex
            first = await channel_approval(ids[0], payload, user, session, key)
            replay = await channel_approval(ids[0], payload, user, session, key)
            assert first == replay and first["revision"] == 3
            with pytest.raises(HTTPException) as conflict:
                await channel_approval(ids[0], payload, user, session, uuid.uuid4().hex)
            assert conflict.value.status_code == 409
            await session.rollback()
            user.auth.owner.id = owner_id
            with pytest.raises(HTTPException) as denied:
                await channel_approval(ids[0], payload, user, session, key)
            assert denied.value.status_code == 404
        finally:
            await session.rollback()
            flag = await session.get(FeatureFlag, "channel_approval")
            assert flag is not None
            flag.enabled = original_flag
            await session.execute(delete(ManagedBot).where(ManagedBot.id == bot_id))
            await session.execute(delete(Owner).where(Owner.id.in_([owner_id, other_id])))
            await session.commit()
    await engine.dispose()
