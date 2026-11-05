from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from test_automatic_audience_postgres import Fixture
from test_automatic_audience_postgres import audience_db as audience_db

from gramly_welcome import flow_delivery, processor
from gramly_welcome.audience import contact_reachable, reachable_contacts
from gramly_welcome.config import Settings
from gramly_welcome.crypto import TokenKeyring
from gramly_welcome.join_activation import build_activation_token
from gramly_welcome.models import (
    Channel,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    DeliveryOperation,
    EventLog,
    FlowDelivery,
    InboxEvent,
    JoinRequest,
    JoinRequestActivation,
    ManagedBot,
)
from gramly_welcome.rate_limit import TelegramRateLimiter
from gramly_welcome.storage import ObjectStorage
from gramly_welcome.workers import delivery

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required"),
]


async def prepare(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch, *, long_chain: bool = False
) -> tuple[int, int]:
    sessions, _, bot_id, channel_id = fixture
    monkeypatch.setattr(processor, "_join_request_greetings_enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(processor, "channel_approval_enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(flow_delivery, "choose_ad", AsyncMock(return_value=None))
    async with sessions() as session, session.begin():
        bot = await session.get(ManagedBot, bot_id)
        channel = await session.get(Channel, channel_id)
        assert bot and channel
        bot.audience_captcha_enabled, bot.audience_captcha_enabled_at = (
            True,
            datetime.now(UTC) - timedelta(days=1),
        )
        flow = ContentFlow(
            bot_id=bot_id, name="Independent greeting", kind="welcome", assignment_mode="all", is_active=True
        )
        session.add(flow)
        await session.flush()
        version = ContentFlowVersion(
            flow_id=flow.id, version=1, status="published", author_telegram_id=1, first_delay_seconds=0
        )
        session.add(version)
        await session.flush()
        session.add(
            ContentStep(
                version_id=version.id,
                position=0,
                payload={"type": "text", "text": "Hello"},
                delay_after_seconds=300 if long_chain else 0,
            )
        )
        if long_chain:
            session.add(
                ContentStep(
                    version_id=version.id,
                    position=1,
                    payload={"type": "text", "text": "Later"},
                    delay_after_seconds=0,
                )
            )
        return bot_id, channel.telegram_id


async def join(
    session: AsyncSession,
    bot_id: int,
    telegram_channel: int,
    *,
    update_id: int = 1,
    user_id: int = 900,
    request_age_seconds: int = 0,
) -> None:
    await processor.process_event(
        session,
        InboxEvent(
            bot_id=bot_id,
            update_id=update_id,
            payload={
                "chat_join_request": {
                    "from": {"id": user_id},
                    "chat": {"id": telegram_channel, "type": "channel"},
                    "date": int((datetime.now(UTC) - timedelta(seconds=request_age_seconds)).timestamp()),
                    "user_chat_id": user_id + 1000000,
                }
            },
        ),
    )


async def visible(session: AsyncSession, bot_id: int) -> int:
    return int(
        await session.scalar(
            select(func.count(Contact.id))
            .join(ManagedBot, ManagedBot.id == Contact.bot_id)
            .where(Contact.bot_id == bot_id, *reachable_contacts())
        )
        or 0
    )


async def send_one(fixture: Fixture, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    sessions, _, _, _ = fixture
    send = AsyncMock()
    monkeypatch.setattr(delivery, "session_factory", sessions)
    monkeypatch.setattr(delivery, "send_delivery_operation", send)
    async with sessions() as session:
        claimed = await flow_delivery.claim_operation_batch(
            session, worker_id="local-worker", limit=1, lease_seconds=60
        )
    assert len(claimed) == 1
    await delivery._process_operation(
        claimed[0].id,
        "local-worker",
        Settings(),
        cast(TelegramRateLimiter, SimpleNamespace(acquire=AsyncMock(return_value=True))),
        cast(ObjectStorage, SimpleNamespace()),
        cast(TokenKeyring, SimpleNamespace()),
    )
    return send


async def test_captcha_does_not_gate_greeting_or_qualify_audience_without_click(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, _, _, _ = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch)
    async with sessions() as session, session.begin():
        await join(session, bot_id, channel)
    async with sessions() as session:
        request = await session.scalar(select(JoinRequest).where(JoinRequest.bot_id == bot_id))
        assert request and request.welcome_delivery_id is not None
        assert await visible(session, bot_id) == 0
        assert await session.scalar(select(func.count(Contact.id)).where(Contact.bot_id == bot_id)) == 1
    send = await send_one(audience_db, monkeypatch)
    send.assert_awaited_once()
    async with sessions() as session:
        assert await visible(session, bot_id) == 0
        assert (
            await session.scalar(
                select(DeliveryOperation.status).join(FlowDelivery).where(FlowDelivery.bot_id == bot_id)
            )
            == "sent"
        )


@pytest.mark.parametrize("when", ["before", "after"])
async def test_real_captcha_callback_qualifies_without_duplicate_greeting(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    sessions, _, _, _ = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch)
    async with sessions() as session, session.begin():
        await join(session, bot_id, channel)
    if when == "after":
        (await send_one(audience_db, monkeypatch)).assert_awaited_once()
    async with sessions() as session, session.begin():
        activation = await session.scalar(
            select(JoinRequestActivation).where(JoinRequestActivation.bot_id == bot_id)
        )
        bot = await session.get(ManagedBot, bot_id)
        assert activation and bot
        token = build_activation_token(activation.public_id, bot.path_secret)
        for update_id in (2, 3):
            await processor.process_event(
                session,
                InboxEvent(
                    bot_id=bot_id,
                    update_id=update_id,
                    payload={"callback_query": {"from": {"id": 900}, "data": "join:" + token}},
                ),
            )
        contact = await session.get(Contact, activation.contact_id)
        assert contact and not contact.bot_started and contact.personal_dialog_started_at is None
        assert contact_reachable(bot, contact) and await visible(session, bot_id) == 1
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(DeliveryOperation.id))
                .join(FlowDelivery)
                .where(FlowDelivery.bot_id == bot_id)
            )
            == 1
        )
    if when == "before":
        (await send_one(audience_db, monkeypatch)).assert_awaited_once()


async def test_no_click_long_greeting_keeps_safe_prefix_and_published_tail(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, _, _, _ = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch, long_chain=True)
    async with sessions() as session, session.begin():
        await join(session, bot_id, channel)
        assert (
            await session.scalar(
                select(func.count(DeliveryOperation.id))
                .join(FlowDelivery)
                .where(FlowDelivery.bot_id == bot_id)
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count(ContentStep.id))
                .join(ContentFlowVersion)
                .join(ContentFlow)
                .where(ContentFlow.bot_id == bot_id)
            )
            == 2
        )
        flow = await session.scalar(select(FlowDelivery).where(FlowDelivery.bot_id == bot_id))
        assert flow and flow.target_expires_at is not None
        assert (flow.target_expires_at - datetime.now(UTC)).total_seconds() <= 300


async def callback(
    session: AsyncSession, bot_id: int, token: str, *, user_id: int = 900, update_id: int = 10
) -> None:
    await processor.process_event(
        session,
        InboxEvent(
            bot_id=bot_id,
            update_id=update_id,
            payload={"callback_query": {"from": {"id": user_id}, "data": "join:" + token}},
        ),
    )


async def test_pre_release_missing_greeting_recovers_only_on_fresh_private_start(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, _, _, _ = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch)
    # Reproduce a pending activation admitted by the pre-release if/elif chain.
    real_schedule = flow_delivery.schedule_content_flow
    monkeypatch.setattr(processor, "schedule_content_flow", AsyncMock(return_value=None))
    async with sessions() as session, session.begin():
        await join(session, bot_id, channel)
        activation = await session.scalar(
            select(JoinRequestActivation).where(JoinRequestActivation.bot_id == bot_id)
        )
        bot = await session.get(ManagedBot, bot_id)
        request = await session.scalar(select(JoinRequest).where(JoinRequest.bot_id == bot_id))
        assert activation and bot and request
        token = build_activation_token(activation.public_id, bot.path_secret)
        request.message_window_expires_at = datetime.now(UTC) - timedelta(minutes=1)
        contact = await session.get(Contact, activation.contact_id)
        assert contact
        # A historical boolean without a private-start timestamp is not proof
        # of stable Telegram write access.
        contact.bot_started = True
        contact.personal_dialog_started_at = None
    monkeypatch.setattr(processor, "schedule_content_flow", real_schedule)
    async with sessions() as session, session.begin():
        # A late captcha click qualifies, but cannot invent temporary write access.
        await callback(session, bot_id, token)
        assert await visible(session, bot_id) == 1
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 0
        )
        # Simulate a different still-unqualified legacy pending activation.
        contact = await session.scalar(select(Contact).where(Contact.bot_id == bot_id))
        assert contact
        contact.consent_status = "none"
        contact.consented_at = None
        await session.flush()
        await processor.process_event(
            session,
            InboxEvent(
                bot_id=bot_id,
                update_id=11,
                payload={
                    "message": {"from": {"id": 900}, "chat": {"type": "private", "id": 900}, "text": "/start"}
                },
            ),
        )
        assert await visible(session, bot_id) == 0
        flow = await session.scalar(select(FlowDelivery).where(FlowDelivery.bot_id == bot_id))
        assert flow and flow.target_chat_id is None and flow.target_expires_at is None
        # Even an earlier granted-at/no-delivery result is repaired, without
        # mistaking the real private /start for audience captcha confirmation.
        assert contact.bot_started and contact.personal_dialog_started_at is not None
        await callback(session, bot_id, token, update_id=12)
        assert await visible(session, bot_id) == 1
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 1
        )
    (await send_one(audience_db, monkeypatch)).assert_awaited_once()


@pytest.mark.parametrize(
    "state",
    [
        "bot_inactive",
        "channel_inactive",
        "channel_disconnected",
        "blocked",
        "unsubscribed",
        "dead",
        "expired",
    ],
)
async def test_old_captcha_callback_preserves_lifecycle_guards(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    sessions, _, _, channel_id = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch)
    async with sessions() as session, session.begin():
        await join(session, bot_id, channel)
        activation = await session.scalar(
            select(JoinRequestActivation).where(JoinRequestActivation.bot_id == bot_id)
        )
        bot = await session.get(ManagedBot, bot_id)
        channel_row = await session.get(Channel, channel_id)
        assert activation and bot and channel_row
        contact = await session.get(Contact, activation.contact_id)
        assert contact
        token = build_activation_token(activation.public_id, bot.path_secret)
        if state == "bot_inactive":
            bot.is_active = False
        elif state == "channel_inactive":
            channel_row.is_active = False
        elif state == "channel_disconnected":
            channel_row.is_active = False
            channel_row.connection_enabled = False
        elif state in {"blocked", "unsubscribed"}:
            contact.consent_status = state
        elif state == "dead":
            contact.delivery_status = "dead"
        else:
            activation.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.flush()
        await callback(session, bot_id, token)
        assert await visible(session, bot_id) == 0
        assert activation.granted_at is None and not contact.bot_started
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 1
        )


async def test_multi_channel_join_queues_independently_and_old_tokens_cannot_qualify(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, _, _, _ = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch)
    async with sessions() as session, session.begin():
        other = Channel(
            bot_id=bot_id, telegram_id=channel - 1, title="Other", is_active=True, connection_enabled=True
        )
        session.add(other)
        await session.flush()
        await join(session, bot_id, channel)
        activation = await session.scalar(
            select(JoinRequestActivation).where(JoinRequestActivation.bot_id == bot_id)
        )
        bot = await session.get(ManagedBot, bot_id)
        assert activation and bot
        old_token = build_activation_token(activation.public_id, bot.path_secret)
        # Renewing the request replaces its captcha token. The superseded
        # button must not qualify this contact, nor affect the other channel.
        await join(session, bot_id, channel, update_id=2)
        await join(session, bot_id, other.telegram_id, update_id=3)
        await callback(session, bot_id, old_token, update_id=4)
        assert await visible(session, bot_id) == 0
        latest = await session.scalar(
            select(JoinRequestActivation)
            .where(JoinRequestActivation.bot_id == bot_id)
            .order_by(JoinRequestActivation.id.desc())
        )
        assert latest
        token = build_activation_token(latest.public_id, bot.path_secret)
        await callback(session, bot_id, token, user_id=901, update_id=5)
        await callback(session, bot_id, token[:-1] + "!", update_id=6)
        assert await visible(session, bot_id) == 0
        await callback(session, bot_id, token, update_id=7)
        assert await visible(session, bot_id) == 1
        # Three genuinely distinct request events, with no additional flow on
        # any old, wrong-user, tampered, or successful captcha callback.
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 3
        )
        assert (
            len(
                set(
                    await session.scalars(
                        select(FlowDelivery.channel_id).where(FlowDelivery.bot_id == bot_id)
                    )
                )
            )
            == 2
        )


async def test_membership_after_no_click_cancels_temporary_target_without_resending(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, _, _, _ = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch)
    async with sessions() as session, session.begin():
        await join(session, bot_id, channel)
        await processor.process_event(
            session,
            InboxEvent(
                bot_id=bot_id,
                update_id=2,
                payload={
                    "chat_member": {
                        "chat": {"id": channel, "type": "channel"},
                        "from": {"id": 900},
                        "old_chat_member": {"status": "left", "user": {"id": 900}},
                        "new_chat_member": {"status": "member", "user": {"id": 900}},
                    }
                },
            ),
        )
        assert await visible(session, bot_id) == 0
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 1
        )
        assert (
            await session.scalar(select(FlowDelivery.status).where(FlowDelivery.bot_id == bot_id))
            == "cancelled"
        )


async def test_known_private_user_captcha_reuses_delivery_even_after_dedupe_window(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, _, _, _ = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch)
    async with sessions() as session, session.begin():
        await processor.process_event(
            session,
            InboxEvent(
                bot_id=bot_id,
                update_id=1,
                payload={
                    "message": {"from": {"id": 900}, "chat": {"type": "private", "id": 900}, "text": "/start"}
                },
            ),
        )
        await join(session, bot_id, channel, update_id=2)
        activation = await session.scalar(
            select(JoinRequestActivation).where(JoinRequestActivation.bot_id == bot_id)
        )
        bot = await session.get(ManagedBot, bot_id)
        flow = await session.scalar(select(FlowDelivery).where(FlowDelivery.bot_id == bot_id))
        assert activation and bot and flow and activation.delivery_id == flow.id
        assert flow.target_chat_id is None and await visible(session, bot_id) == 0
        flow.created_at = datetime.now(UTC) - timedelta(minutes=10)
        token = build_activation_token(activation.public_id, bot.path_secret)
        await callback(session, bot_id, token)
        assert await visible(session, bot_id) == 1
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 1
        )


@pytest.mark.parametrize("empty", [False, True])
async def test_expired_repeat_preserves_granted_history_without_recovering_empty_delivery(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch, empty: bool
) -> None:
    sessions, _, _, _ = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch)
    async with sessions() as session, session.begin():
        await join(session, bot_id, channel)
        activation = await session.scalar(
            select(JoinRequestActivation).where(JoinRequestActivation.bot_id == bot_id)
        )
        bot = await session.get(ManagedBot, bot_id)
        flow = await session.scalar(select(FlowDelivery).where(FlowDelivery.bot_id == bot_id))
        assert activation and bot and flow
        token = build_activation_token(activation.public_id, bot.path_secret)
        await callback(session, bot_id, token)
        assert activation.status == "granted" and activation.granted_at is not None
        granted_at, error = activation.granted_at, activation.error
        if empty:
            await session.delete(flow)
            await session.flush()
            await session.refresh(activation)
            assert activation.delivery_id is None
        activation.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await callback(session, bot_id, token, update_id=11)
        assert (activation.status, activation.granted_at, activation.error) == ("granted", granted_at, error)
        if empty:
            # Even real new write access cannot resurrect an expired activation.
            await processor.process_event(
                session,
                InboxEvent(
                    bot_id=bot_id,
                    update_id=12,
                    payload={
                        "message": {
                            "from": {"id": 900},
                            "chat": {"type": "private", "id": 900},
                            "text": "/start gramly_" + token,
                        }
                    },
                ),
            )
        assert await session.scalar(
            select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id)
        ) == (0 if empty else 1)
        assert (activation.status, activation.granted_at, activation.error) == ("granted", granted_at, error)


async def returning_contact(
    session: AsyncSession,
    bot_id: int,
    *,
    historical: bool = False,
    private: bool = False,
    excluded: str | None = None,
) -> Contact:
    now = datetime.now(UTC)
    status = excluded if excluded in {"blocked", "unsubscribed"} else "none" if historical else "active"
    contact = Contact(
        bot_id=bot_id,
        telegram_id=900,
        consent_status=status,
        consented_at=now if status == "active" else None,
        first_seen_at=now - timedelta(days=2) if historical else now,
        delivery_status="dead" if excluded == "dead" else "live",
        unsubscribed_at=now if excluded == "unsubscribed_at" else None,
        bot_started=private,
        personal_dialog_started_at=now if private else None,
    )
    session.add(contact)
    await session.flush()
    return contact


@pytest.mark.parametrize("historical", [False, True])
async def test_qualified_or_grandfathered_returner_gets_greeting_without_private_start(
    audience_db: Fixture,
    monkeypatch: pytest.MonkeyPatch,
    historical: bool,
) -> None:
    sessions, _, _, _ = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch)
    async with sessions() as session, session.begin():
        contact = await returning_contact(session, bot_id, historical=historical)
        assert await visible(session, bot_id) == 1
        await join(session, bot_id, channel)
        request = await session.scalar(select(JoinRequest).where(JoinRequest.bot_id == bot_id))
        assert request and request.welcome_delivery_id is not None
        assert (
            await session.scalar(
                select(func.count(JoinRequestActivation.id)).where(JoinRequestActivation.bot_id == bot_id)
            )
            == 0
        )
        flow = await session.get(FlowDelivery, request.welcome_delivery_id)
        assert flow and flow.target_chat_id == 1000900 and flow.target_expires_at is not None
        assert not contact.bot_started and contact.personal_dialog_started_at is None
    (await send_one(audience_db, monkeypatch)).assert_awaited_once()


async def test_second_channel_after_first_captcha_gets_independent_greeting(
    audience_db: Fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions, _, _, _ = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch)
    async with sessions() as session, session.begin():
        await join(session, bot_id, channel)
        activation = await session.scalar(
            select(JoinRequestActivation).where(JoinRequestActivation.bot_id == bot_id)
        )
        bot = await session.get(ManagedBot, bot_id)
        assert activation and bot
        token = build_activation_token(activation.public_id, bot.path_secret)
        await callback(session, bot_id, token, update_id=2)
        contact = await session.get(Contact, activation.contact_id)
        assert contact and not contact.bot_started and contact.personal_dialog_started_at is None
        assert await visible(session, bot_id) == 1
        other = Channel(
            bot_id=bot_id, telegram_id=channel - 1, title="Second", is_active=True, connection_enabled=True
        )
        session.add(other)
        await session.flush()
        await join(session, bot_id, other.telegram_id, update_id=3)
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 2
        )
        assert (
            await session.scalar(
                select(func.count(JoinRequestActivation.id)).where(JoinRequestActivation.bot_id == bot_id)
            )
            == 1
        )
        assert (
            len(
                set(
                    await session.scalars(
                        select(FlowDelivery.channel_id).where(FlowDelivery.bot_id == bot_id)
                    )
                )
            )
            == 2
        )
        assert all(
            await session.scalars(select(JoinRequest.welcome_delivery_id).where(JoinRequest.bot_id == bot_id))
        )


@pytest.mark.parametrize("excluded", ["dead", "blocked", "unsubscribed", "unsubscribed_at"])
@pytest.mark.parametrize("private", [False, True])
async def test_disabled_flag_captcha_greetings_preserve_excluded_contact_guards(
    audience_db: Fixture,
    monkeypatch: pytest.MonkeyPatch,
    excluded: str,
    private: bool,
) -> None:
    sessions, _, _, _ = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch)
    async with sessions() as session, session.begin():
        await returning_contact(session, bot_id, excluded=excluded, private=private)
        await join(session, bot_id, channel)
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 0
        )
        assert (
            await session.scalar(
                select(func.count(JoinRequestActivation.id)).where(JoinRequestActivation.bot_id == bot_id)
            )
            == 0
        )
        assert await visible(session, bot_id) == 0


@pytest.mark.parametrize("inactive", ["channel", "disconnected", "flow"])
async def test_returning_contact_never_bypasses_inactive_channel_or_flow(
    audience_db: Fixture,
    monkeypatch: pytest.MonkeyPatch,
    inactive: str,
) -> None:
    sessions, _, _, channel_id = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch)
    async with sessions() as session, session.begin():
        await returning_contact(session, bot_id)
        if inactive == "flow":
            flow = await session.scalar(select(ContentFlow).where(ContentFlow.bot_id == bot_id))
            assert flow
            flow.is_active = False
        else:
            row = await session.get(Channel, channel_id)
            assert row
            row.is_active = False
            if inactive == "disconnected":
                row.connection_enabled = False
        await session.flush()
        await join(session, bot_id, channel)
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 0
        )


async def test_expired_returning_contact_window_keeps_explicit_diagnostic(
    audience_db: Fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions, _, _, _ = audience_db
    bot_id, channel = await prepare(audience_db, monkeypatch)
    async with sessions() as session, session.begin():
        await returning_contact(session, bot_id)
        await join(session, bot_id, channel, request_age_seconds=600)
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 0
        )
        log = await session.scalar(
            select(EventLog).where(
                EventLog.bot_id == bot_id, EventLog.event_type == "join_request_greeting_skipped"
            )
        )
        assert log and log.context["reason"] == "temporary_chat_expired"
