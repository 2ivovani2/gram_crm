from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from gramly_welcome import app_api, audience_backfill
from gramly_welcome.app_api import CurrentWebUser, audience, audience_export
from gramly_welcome.audience import answer_challenge, contact_reachable, reachable_contacts
from gramly_welcome.broadcasts import claim_broadcast_recipients, launch_broadcast, save_broadcast
from gramly_welcome.models import (
    BroadcastRecipient,
    Channel,
    ClientMessage,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    EventLog,
    InboxEvent,
    ManagedBot,
    Owner,
    SubscriberChallenge,
)
from gramly_welcome.owner_repository import set_audience_captcha
from gramly_welcome.processor import process_event
from gramly_welcome.rotation import schedule_rotation_recommendation

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required",
)]
Fixture = tuple[async_sessionmaker[AsyncSession], int, int, int]


@pytest.fixture
async def audience_db() -> AsyncIterator[Fixture]:
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    owner_id = 0
    try:
        async with sessions() as s:
            uid = -(uuid.uuid4().int % 1_000_000_000)
            owner = Owner(telegram_id=uid)
            s.add(owner)
            await s.flush()
            owner_id = owner.id
            bot = ManagedBot(owner_id=owner.id, public_id=uuid.uuid4(), telegram_id=uid,
                             username="audience_test_bot", display_name="Test", token_ciphertext="test",
                             webhook_secret="test", path_secret="test", is_active=True)
            s.add(bot)
            await s.flush()
            channel = Channel(connection_enabled=True, bot_id=bot.id, telegram_id=uid, title="Test", is_active=True)
            s.add(channel)
            await s.commit()
            yield sessions, owner.id, bot.id, channel.id
    finally:
        if owner_id:
            async with sessions() as s, s.begin():
                await s.execute(delete(Owner).where(Owner.id == owner_id))
        await engine.dispose()


async def private_message(s: AsyncSession, bot_id: int, uid: int, text: str) -> None:
    await process_event(s, InboxEvent(bot_id=bot_id, update_id=abs(uid), payload={
        "message": {"from": {"id": uid}, "chat": {"type": "private", "id": uid}, "text": text},
    }))


async def legacy_opt_out(session: AsyncSession, bot_id: int, uid: int) -> None:
    await session.execute(update(Contact).where(Contact.bot_id == bot_id, Contact.telegram_id == uid)
                          .values(consent_status="unsubscribed", unsubscribed_at=datetime.now(UTC)))


@pytest.mark.parametrize("per_channel", [True, False])
async def test_bot_list_counts_do_not_multiply_channels_and_contacts(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch, per_channel: bool,
) -> None:
    sessions, owner_id, bot_id, channel_id = audience_db
    monkeypatch.setattr(app_api, "channel_approval_enabled", AsyncMock(return_value=per_channel))
    async with sessions() as s:
        original = await s.get(ManagedBot, bot_id)
        channel = await s.get(Channel, channel_id)
        assert original is not None and channel is not None
        original.auto_approve = True
        original.audience_captcha_enabled = True
        channel.is_active = False
        for index in range(3):
            s.add(Channel(connection_enabled=True, bot_id=bot_id, telegram_id=-(index + 1), title="Test", is_active=True,
                          auto_approve=index < 2))
        for index in range(7):
            s.add(Contact(bot_id=bot_id, telegram_id=index + 1, first_name="Test",
                          consent_status="unsubscribed" if index == 0 else "blocked" if index == 1 else "none"))
        foreign = Owner(telegram_id=-(uuid.uuid4().int % 1_000_000_000))
        s.add(foreign)
        await s.flush()
        added = []
        for owner, active in ((owner_id, True), (owner_id, False), (foreign.id, True)):
            bot = ManagedBot(owner_id=owner, public_id=uuid.uuid4(), telegram_id=-(uuid.uuid4().int % 1_000_000_000),
                             username="list_test_bot", display_name="Test", token_ciphertext="test",
                             webhook_secret="test", path_secret="test", is_active=active)
            s.add(bot)
            added.append(bot)
        await s.flush()
        # The additional rows stay inside this transaction and roll back with the session.
        execute = AsyncMock(wraps=s.execute)
        monkeypatch.setattr(s, "execute", execute)
        user = cast(CurrentWebUser, SimpleNamespace(auth=SimpleNamespace(owner=SimpleNamespace(id=owner_id))))
        result = await app_api.bots(user=user, session=s)
        execute.assert_awaited_once()
        rows = cast(list[dict[str, Any]], result["bots"])
        assert [row["id"] for row in rows] == [bot_id, added[0].id]
        assert rows[0]["channels"] == 3 and rows[0]["contacts"] == 7
        assert rows[0]["approval_channels"] == (2 if per_channel else 3)
        assert rows[0]["audience_captcha_enabled"] is True
        assert rows[1]["channels"] == rows[1]["contacts"] == rows[1]["approval_channels"] == 0
        statement = execute.call_args.args[0]
        assert statement.get_final_froms() == [ManagedBot.__table__]
        sql = str(statement.compile(dialect=s.get_bind().dialect, compile_kwargs={"literal_binds": True}))
        explained = await s.scalar(text(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}"))
        pending = [explained[0]["Plan"]]
        nodes = []
        while pending:
            node = pending.pop()
            nodes.append(node)
            pending.extend(node.get("Plans", []))
        assert not any("Join Type" in node for node in nodes)
        assert sum(node.get("Parent Relationship") == "SubPlan" for node in nodes) == 3


async def test_captcha_off_collects_contacts_and_removed_stop_command_has_no_effect(
    audience_db: Fixture,
) -> None:
    sessions, _, bot_id, _ = audience_db
    async with sessions() as s:
        await process_event(s, InboxEvent(bot_id=bot_id, update_id=100, payload={
            "callback_query": {"from": {"id": 101}, "data": "arbitrary"},
        }))
        await s.commit()
        contact = await s.scalar(select(Contact).where(Contact.bot_id == bot_id, Contact.telegram_id == 101))
        assert contact is not None
        assert not contact.bot_started and contact.personal_dialog_started_at is None
        bot = await s.get(ManagedBot, bot_id)
        assert bot is not None and contact_reachable(bot, contact)
        await private_message(s, bot_id, 101, "/start")
        await s.commit()
        await s.refresh(contact)
        bot = await s.get(ManagedBot, bot_id)
        assert bot is not None and contact_reachable(bot, contact)
        assert contact.consent_status == "none" and contact.consented_at is None
        assert await s.scalar(select(func.count(ClientMessage.id)).where(ClientMessage.bot_id == bot_id)) == 0
        await private_message(s, bot_id, 101, "/stop")
        await s.commit()
        await private_message(s, bot_id, 101, "/start")
        await s.commit()
        await s.refresh(contact)
        assert contact_reachable(bot, contact)
        await private_message(s, bot_id, 101, "/subscribe")
        await s.commit()
        await s.refresh(contact)
        assert contact_reachable(bot, contact)


async def test_counter_export_and_broadcast_share_eligibility(audience_db: Fixture) -> None:
    sessions, owner_id, bot_id, channel_id = audience_db
    now = datetime.now(UTC)
    async with sessions() as s:
        contacts = [Contact(bot_id=bot_id, telegram_id=200+i, bot_started=True,
                            personal_dialog_started_at=now, delivery_status="live", consent_status="none",
                            source_channel_id=channel_id) for i in range(6)]
        contacts[1].consent_status = "unsubscribed"
        contacts[1].unsubscribed_at = now
        contacts[2].consent_status = "blocked"
        contacts[3].delivery_status = "dead"
        contacts[4].bot_started = False
        contacts[5].personal_dialog_started_at = None  # Existing collected contacts do not need a personal-start timestamp.
        s.add_all(contacts)
        await s.commit()
        user = cast(CurrentWebUser, SimpleNamespace(auth=SimpleNamespace(owner=SimpleNamespace(id=owner_id))))
        result = await audience(user=user, session=s, bot_id=bot_id, source_channel_id=channel_id,
                                status_filter="active", q="", page=1)
        assert result["total"] == 3
        exported = await audience_export(user=user, session=s, bot_id=bot_id, source_channel_id=channel_id)
        assert len(bytes(exported.body).decode().splitlines()) == 4
        broadcast = await save_broadcast(s, owner_id=owner_id, bot_id=bot_id, source_channel_id=channel_id,
            name="Test", content={"payload": {"type": "text", "text": "Test"}, "attachments": [],
                                  "keyboard": None}, idempotency_key=uuid.uuid4().hex)
        _, count = await launch_broadcast(s, owner_id=owner_id, broadcast_id=broadcast.id, scheduled_at=None)
        assert count == 3
        recipient = await s.scalar(select(BroadcastRecipient).where(BroadcastRecipient.broadcast_id == broadcast.id))
        assert recipient is not None and recipient.contact_id in {contacts[0].id, contacts[4].id, contacts[5].id}
        await legacy_opt_out(s, bot_id, 200)
        await s.commit()
        await s.refresh(contacts[0])
        bot = await s.get(ManagedBot, bot_id)
        assert bot is not None and not contact_reachable(bot, contacts[0])
        assert await s.scalar(select(func.count(Contact.id)).join(ManagedBot).where(
            Contact.bot_id == bot_id, *reachable_contacts())) == 2


async def test_worker_rechecks_historical_opt_out_after_limiter_wait(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gramly_welcome.workers import delivery

    sessions, owner_id, bot_id, _ = audience_db
    async with sessions() as s:
        await private_message(s, bot_id, 601, "/start")
        await s.commit()
        broadcast = await save_broadcast(s, owner_id=owner_id, bot_id=bot_id, source_channel_id=None,
            name="Test", content={"payload":{"type":"text","text":"Test"},"attachments":[],"keyboard":None},
            idempotency_key=uuid.uuid4().hex)
        await launch_broadcast(s, owner_id=owner_id, broadcast_id=broadcast.id, scheduled_at=None)
        recipient = await s.scalar(select(BroadcastRecipient).where(BroadcastRecipient.broadcast_id == broadcast.id))
        assert recipient is not None
        claimed = await claim_broadcast_recipients(s, worker_id="test", limit=1, lease_seconds=60)
        assert [row.id for row in claimed] == [recipient.id]

    async def acquire(*_args: object, **_kwargs: object) -> bool:
        async with sessions() as s:
            await legacy_opt_out(s, bot_id, 601)
            await s.commit()
        return True

    @asynccontextmanager
    async def client(*_args: object) -> AsyncIterator[object]:
        yield object()

    send = AsyncMock()
    monkeypatch.setattr(delivery, "session_factory", sessions)
    monkeypatch.setattr(delivery, "bot_client", client)
    monkeypatch.setattr(delivery, "send_compiled_operation", send)
    await delivery._process_broadcast_recipient(
        recipient.id, "test", cast(Any, None), cast(Any, SimpleNamespace(acquire=acquire)),
        cast(Any, SimpleNamespace(decrypt=lambda _: "fake-token")), cast(Any, None),
    )
    send.assert_not_awaited()
    async with sessions() as s:
        refreshed = await s.get(BroadcastRecipient, recipient.id)
        assert refreshed is not None and refreshed.status == "unsubscribed"


async def test_legacy_captcha_cannot_cancel_later_stop(audience_db: Fixture) -> None:
    sessions, _, bot_id, channel_id = audience_db
    now = datetime.now(UTC)
    async with sessions() as s:
        contact = Contact(bot_id=bot_id, telegram_id=301, bot_started=True,
                          consent_status="unsubscribed", unsubscribed_at=now, delivery_status="live")
        s.add(contact)
        await s.flush()
        challenge = SubscriberChallenge(bot_id=bot_id, contact_id=contact.id, source_channel_id=channel_id,
            created_at=now-timedelta(minutes=1), expires_at=now+timedelta(minutes=5), answer="ok", options=["ok"])
        s.add(challenge)
        await s.commit()
        assert await answer_challenge(s, bot_id=bot_id, contact_id=contact.id,
                                      public_token=str(challenge.public_token), answer="ok") == "invalid"
        await s.commit()
        await s.refresh(contact)
        assert contact.consent_status == "unsubscribed" and contact.unsubscribed_at == now


async def test_legacy_emoji_captcha_rollback_and_repeated_callback(audience_db: Fixture) -> None:
    sessions, _, bot_id, channel_id = audience_db
    now = datetime.now(UTC)
    async with sessions() as s:
        contact = Contact(bot_id=bot_id, telegram_id=302, bot_started=True, delivery_status="live")
        s.add(contact)
        await s.flush()
        challenge = SubscriberChallenge(bot_id=bot_id, contact_id=contact.id, source_channel_id=channel_id,
            created_at=now, expires_at=now + timedelta(minutes=10), answer="⭐", options=["⭐", "🦖"])
        s.add(challenge)
        await s.commit()
        contact_id, token = contact.id, str(challenge.public_token)
        assert await answer_challenge(s, bot_id=bot_id, contact_id=contact_id,
                                      public_token=token, answer="⭐") == "passed"
        await s.rollback()
    async with sessions() as s:
        assert await answer_challenge(s, bot_id=bot_id, contact_id=contact_id,
                                      public_token=token, answer="⭐") == "passed"
        await s.commit()
        assert await answer_challenge(s, bot_id=bot_id, contact_id=contact_id,
                                      public_token=token, answer="⭐") == "invalid"
        await s.commit()
        assert await s.scalar(select(func.count(ClientMessage.id)).where(ClientMessage.bot_id == bot_id)) == 1
        verified_contact = await s.get(Contact, contact_id)
        bot = await s.get(ManagedBot, bot_id)
        assert verified_contact is not None and bot is not None and contact_reachable(bot, verified_contact)


@pytest.mark.parametrize("blocked", ["blocked", "dead"])
async def test_legacy_captcha_preserves_blocked_contact(audience_db: Fixture, blocked: str) -> None:
    sessions, _, bot_id, channel_id = audience_db
    now = datetime.now(UTC)
    async with sessions() as s:
        contact = Contact(bot_id=bot_id, telegram_id=303, bot_started=True,
                          consent_status="blocked" if blocked == "blocked" else "none",
                          delivery_status="dead" if blocked == "dead" else "live")
        s.add(contact)
        await s.flush()
        challenge = SubscriberChallenge(bot_id=bot_id, contact_id=contact.id, source_channel_id=channel_id,
            created_at=now, expires_at=now + timedelta(minutes=10), answer="⭐", options=["⭐"])
        s.add(challenge)
        await s.commit()
        assert await answer_challenge(s, bot_id=bot_id, contact_id=contact.id,
                                      public_token=str(challenge.public_token), answer="⭐") == "invalid"
        await s.commit()
        await s.refresh(contact)
        bot = await s.get(ManagedBot, bot_id)
        assert bot is not None and not contact_reachable(bot, contact)
        assert await s.scalar(select(func.count(ClientMessage.id)).where(ClientMessage.bot_id == bot_id)) == 0


@pytest.mark.parametrize("state", ["blocked", "dead", "stop"])
async def test_legacy_captcha_preserves_concurrent_opt_out(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    sessions, _, bot_id, channel_id = audience_db
    now = datetime.now(UTC)
    async with sessions() as s:
        contact = Contact(bot_id=bot_id, telegram_id=304, bot_started=True, delivery_status="live")
        s.add(contact)
        await s.flush()
        challenge = SubscriberChallenge(bot_id=bot_id, contact_id=contact.id, source_channel_id=channel_id,
            created_at=now, expires_at=now + timedelta(minutes=10), answer="⭐", options=["⭐"])
        s.add(challenge)
        await s.commit()
        contact_id, token = contact.id, str(challenge.public_token)
        original_get = s.get

        async def load_then_opt_out(*args: Any, **kwargs: Any) -> Any:
            loaded = await original_get(*args, **kwargs)
            async with sessions() as concurrent, concurrent.begin():
                changes = {"consent_status": "blocked"} if state == "blocked" else (
                    {"delivery_status": "dead"} if state == "dead" else
                    {"consent_status": "unsubscribed", "unsubscribed_at": now + timedelta(seconds=1)}
                )
                await concurrent.execute(update(Contact).where(Contact.id == contact_id).values(**changes))
            return loaded

        monkeypatch.setattr(s, "get", load_then_opt_out)
        assert await answer_challenge(s, bot_id=bot_id, contact_id=contact_id,
                                      public_token=token, answer="⭐") == "invalid"
        await s.commit()
        await s.refresh(contact)
        bot = await original_get(ManagedBot, bot_id)
        assert bot is not None and not contact_reachable(bot, contact)
        assert await s.scalar(select(func.count(ClientMessage.id)).where(ClientMessage.bot_id == bot_id)) == 0


async def test_transfer_preserves_audience_and_removes_old_owner_access(audience_db: Fixture) -> None:
    from gramly_welcome.bot_transfer import transfer_bot

    sessions, old_owner_id, bot_id, _ = audience_db
    target_id = 0
    try:
        async with sessions() as s:
            target = Owner(telegram_id=-(uuid.uuid4().int % 1_000_000_000))
            s.add(target)
            await s.flush()
            target_id = target.id
            await private_message(s, bot_id, 701, "/start")
            await private_message(s, bot_id, 702, "/start")
            await legacy_opt_out(s, bot_id, 702)
            await s.commit()
            await transfer_bot(s, bot_id=bot_id, target_owner_id=target_id,
                               admin_username="test", reason="Integration test")
            await s.commit()
            for oid, expected in ((old_owner_id, 0), (target_id, 1)):
                user = cast(CurrentWebUser, SimpleNamespace(auth=SimpleNamespace(owner=SimpleNamespace(id=oid))))
                result = await audience(user=user, session=s, bot_id=bot_id, source_channel_id=None,
                                        status_filter="active", q="", page=1)
                assert result["total"] == expected
    finally:
        if target_id:
            async with sessions() as s, s.begin():
                await s.execute(delete(Owner).where(Owner.id == target_id))


async def test_existing_subscribe_link_no_longer_creates_captcha(audience_db: Fixture) -> None:
    from gramly_welcome.audience import build_subscribe_token

    sessions, _, bot_id, channel_id = audience_db
    async with sessions() as s:
        flow = ContentFlow(bot_id=bot_id, name="Test", kind="welcome")
        s.add(flow)
        await s.flush()
        version = ContentFlowVersion(flow_id=flow.id, version=1, status="published", author_telegram_id=401)
        s.add(version)
        await s.flush()
        step = ContentStep(version_id=version.id, position=0, payload={"type": "text", "text": "Test"})
        s.add(step)
        await s.commit()
        token = build_subscribe_token(step.id, channel_id, "test")
        await private_message(s, bot_id, 401, f"/start {token}")
        await s.commit()
        contact = await s.scalar(select(Contact).where(Contact.bot_id == bot_id, Contact.telegram_id == 401))
        assert contact is not None and contact.source_channel_id == channel_id
        assert contact.personal_dialog_started_at is not None
        assert await s.scalar(select(func.count(SubscriberChallenge.id)).where(SubscriberChallenge.bot_id == bot_id)) == 0


async def test_per_bot_captcha_switch_preserves_old_audience_and_shared_counts(audience_db: Fixture) -> None:
    from gramly_welcome.dashboard_collect import sample

    sessions, owner_id, bot_id, _ = audience_db
    async with sessions() as s:
        await private_message(s, bot_id, 801, "/start")
        await s.commit()
        bot = await set_audience_captcha(s, owner_id=owner_id, bot_id=bot_id, enabled=True)
        assert bot is not None
        await s.commit()
        cutoff = bot.audience_captcha_enabled_at
        await private_message(s, bot_id, 802, "/start")
        await private_message(s, bot_id, 802, "/start")
        other = ManagedBot(owner_id=owner_id, public_id=uuid.uuid4(), telegram_id=-uuid.uuid4().int % 1_000_000_000,
            username="other_bot", display_name="Other", token_ciphertext="test", webhook_secret="test", path_secret="test")
        s.add(other)
        await s.flush()
        await private_message(s, other.id, 803, "/start")
        await s.commit()
        challenge = await s.scalar(select(SubscriberChallenge).where(SubscriberChallenge.bot_id == bot_id))
        assert challenge is not None
        assert await s.scalar(select(func.count(SubscriberChallenge.id)).where(SubscriberChallenge.bot_id == bot_id)) == 1
        assert await s.scalar(select(func.count(ClientMessage.id)).where(ClientMessage.bot_id == bot_id)) == 1
        pending = await s.get(Contact, challenge.contact_id)
        assert pending is not None and not contact_reachable(bot, pending)
        assert await set_audience_captcha(s, owner_id=owner_id + 1, bot_id=bot_id, enabled=False) is None
        await set_audience_captcha(s, owner_id=owner_id, bot_id=bot_id, enabled=True)
        assert bot.audience_captcha_enabled_at == cutoff
        user = cast(CurrentWebUser, SimpleNamespace(auth=SimpleNamespace(owner=SimpleNamespace(id=owner_id))))
        result = await audience(user=user, session=s, bot_id=None, source_channel_id=None,
                               status_filter="active", q="", page=1)
        exported = await audience_export(user=user, session=s, bot_id=None, source_channel_id=None)
        assert result["total"] == 2 and len(bytes(exported.body).decode().splitlines()) == 3
        now = datetime.now(UTC)
        usage = await sample(s, "hello", "usage", {"since": now - timedelta(days=7), "until": now, "days": 7})
        assert usage["bot_subscriptions"] == 2
        assert await s.scalar(select(func.count(Contact.id)).join(ManagedBot).where(
            ManagedBot.owner_id == owner_id, *reachable_contacts())) == 2
        broadcast = await save_broadcast(s, owner_id=owner_id, bot_id=bot_id, source_channel_id=None,
            name="Test", content={"payload": {"type": "text", "text": "Test"}, "attachments": [], "keyboard": None},
            idempotency_key=uuid.uuid4().hex)
        _, count = await launch_broadcast(s, owner_id=owner_id, broadcast_id=broadcast.id, scheduled_at=None)
        assert count == 1  # Old personal start is grandfathered; new pending captcha is excluded.
        await process_event(s, InboxEvent(bot_id=bot_id, update_id=900, payload={"callback_query": {
            "from": {"id": 802}, "data": f"consent:{challenge.public_token}:{challenge.answer}"}}))
        await s.commit()
        await s.refresh(pending)
        assert contact_reachable(bot, pending)
        await legacy_opt_out(s, bot_id, 802)
        await private_message(s, bot_id, 802, "/start")
        await s.commit()
        await s.refresh(pending)
        assert not contact_reachable(bot, pending)
        await private_message(s, bot_id, 802, "/subscribe")
        await s.commit()
        await s.refresh(pending)
        assert not contact_reachable(bot, pending)
        await private_message(s, bot_id, 804, "/start")
        await s.commit()
        fresh = await s.scalar(select(Contact).where(Contact.bot_id == bot_id, Contact.telegram_id == 804))
        assert fresh is not None and not contact_reachable(bot, fresh)
        await set_audience_captcha(s, owner_id=owner_id, bot_id=bot_id, enabled=False)
        await s.commit()
        assert contact_reachable(bot, fresh)
        await set_audience_captcha(s, owner_id=owner_id, bot_id=bot_id, enabled=True)
        await s.commit()
        assert contact_reachable(bot, fresh)  # Already available during the off interval.


async def test_captcha_setter_refreshes_stale_identity_map(audience_db: Fixture) -> None:
    sessions, owner_id, bot_id, _ = audience_db
    async with sessions() as first:
        stale = await first.get(ManagedBot, bot_id)
        assert stale is not None and not stale.audience_captcha_enabled
        async with sessions() as second:
            enabled = await set_audience_captcha(second, owner_id=owner_id, bot_id=bot_id, enabled=True)
            assert enabled is not None
            cutoff = enabled.audience_captcha_enabled_at
            assert cutoff is not None
            await second.commit()
        assert not stale.audience_captcha_enabled
        disabled = await set_audience_captcha(first, owner_id=owner_id, bot_id=bot_id, enabled=False)
        assert disabled is stale and not disabled.audience_captcha_enabled
        assert disabled.audience_captcha_enabled_at == cutoff
        await first.commit()
    async with sessions() as check:
        actual = await check.get(ManagedBot, bot_id)
        assert actual is not None and not actual.audience_captcha_enabled
        assert actual.audience_captcha_enabled_at == cutoff
        changes = list(await check.scalars(select(EventLog).where(
            EventLog.bot_id == bot_id, EventLog.event_type == "audience_captcha_changed",
        ).order_by(EventLog.id)))
        assert [change.context for change in changes] == [{"enabled": True}, {"enabled": False}]


@pytest.mark.parametrize("entry", ["start", "subscribe", "link", "message"])
async def test_captcha_covers_all_personal_entries(audience_db: Fixture, entry: str) -> None:
    from gramly_welcome.audience import build_subscribe_token

    sessions, owner_id, bot_id, channel_id = audience_db
    async with sessions() as s:
        bot = await set_audience_captcha(s, owner_id=owner_id, bot_id=bot_id, enabled=True)
        assert bot is not None
        text = {"start": "/start", "subscribe": "/subscribe", "message": "hello"}.get(entry, "")
        if entry == "link":
            flow = ContentFlow(bot_id=bot_id, name="Test", kind="welcome")
            s.add(flow)
            await s.flush()
            version = ContentFlowVersion(flow_id=flow.id, version=1, status="published", author_telegram_id=1)
            s.add(version)
            await s.flush()
            step = ContentStep(version_id=version.id, position=0, payload={"type": "text", "text": "Test"})
            s.add(step)
            await s.flush()
            text = "/start " + build_subscribe_token(step.id, channel_id, "test")
        await s.commit()
        await private_message(s, bot_id, 805, text)
        await s.commit()
        challenge = await s.scalar(select(SubscriberChallenge).where(SubscriberChallenge.bot_id == bot_id))
        if entry == "link":
            assert challenge is None
            linked = await s.scalar(select(Contact).where(Contact.bot_id == bot_id, Contact.telegram_id == 805))
            assert linked is not None and linked.source_channel_id == channel_id and contact_reachable(bot, linked)
            return
        assert challenge is not None
        contact = await s.get(Contact, challenge.contact_id)
        assert contact is not None and not contact_reachable(bot, contact)
        assert await answer_challenge(s, bot_id=bot_id, contact_id=contact.id,
                                      public_token=str(challenge.public_token), answer=challenge.answer) == "passed"
        await s.commit()
        await s.refresh(contact)
        assert contact_reachable(bot, contact)
        if entry == "link":
            assert contact.source_channel_id == channel_id
        challenge.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await private_message(s, bot_id, 805, text)
        await s.commit()
        assert await s.scalar(select(func.count(SubscriberChallenge.id)).where(SubscriberChallenge.bot_id == bot_id)) == 1


async def test_persistent_activation_does_not_bypass_captcha(audience_db: Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import join_activation
    from gramly_welcome.join_activation import grant_activation, load_activation_context
    from gramly_welcome.models import JoinRequest, JoinRequestActivation

    sessions, owner_id, bot_id, channel_id = audience_db
    async with sessions() as s:
        bot = await set_audience_captcha(s, owner_id=owner_id, bot_id=bot_id, enabled=True)
        assert bot is not None
        now = datetime.now(UTC)
        contact = Contact(bot_id=bot_id, telegram_id=806, delivery_status="live", first_seen_at=now + timedelta(microseconds=1))
        s.add(contact)
        await s.flush()
        request = JoinRequest(bot_id=bot_id, channel_id=channel_id, contact_id=contact.id, telegram_update_id=800)
        s.add(request)
        await s.flush()
        activation = JoinRequestActivation(join_request_id=request.id, bot_id=bot_id, contact_id=contact.id,
            public_id=uuid.uuid4(), token_digest="test", due_at=now, expires_at=now + timedelta(days=1))
        s.add(activation)
        await s.commit()
        monkeypatch.setattr(join_activation, "schedule_content_flow", AsyncMock(return_value=None))
        context = await load_activation_context(s, activation_id=activation.id, for_update=True)
        assert context is not None
        await grant_activation(s, context=context, event_key="test", now=now)
        await s.commit()
        await s.refresh(contact)
        assert contact.bot_started and not contact_reachable(bot, contact)
        assert await s.scalar(select(func.count(SubscriberChallenge.id)).where(SubscriberChallenge.bot_id == bot_id)) == 1


async def test_rotation_is_fail_closed_without_enable_flag() -> None:
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None
    await schedule_rotation_recommendation(session, departure_id=1)
    session.execute.assert_not_awaited()


async def test_backfill_requires_evidence_and_preserves_opt_out(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions, _, bot_id, _ = audience_db
    now = datetime.now(UTC)
    earlier = now - timedelta(days=2)
    async with sessions() as s:
        proven = Contact(bot_id=bot_id, telegram_id=501, bot_started=True,
                         consent_status="unsubscribed", unsubscribed_at=now)
        callback_only = Contact(bot_id=bot_id, telegram_id=502, bot_started=True)
        mismatched_chat = Contact(bot_id=bot_id, telegram_id=503, bot_started=True)
        group_only = Contact(bot_id=bot_id, telegram_id=504, bot_started=True)
        expired_evidence = Contact(bot_id=bot_id, telegram_id=505, bot_started=True)
        never_started = Contact(bot_id=bot_id, telegram_id=506, bot_started=False)
        s.add_all([proven, callback_only, mismatched_chat, group_only, expired_evidence, never_started])
        s.add(InboxEvent(bot_id=bot_id, source_key=f"bot:{bot_id}", update_id=501, payload={"message": {
            "from": {"id": 501}, "chat": {"type": "private", "id": 501}, "text": "/start",
        }}))
        for update_id, uid, chat_id, chat_type, received_at in (
            (1501, 501, 501, "private", earlier),
            (1503, 503, 999, "private", now),
            (1504, 504, 504, "supergroup", now),
            (1505, 505, 505, "private", now - timedelta(days=31)),
            (1506, 506, 506, "private", now),
        ):
            s.add(InboxEvent(bot_id=bot_id, source_key=f"bot:{bot_id}", update_id=update_id,
                             received_at=received_at, payload={"message": {
                                 "from": {"id": uid}, "chat": {"type": chat_type, "id": chat_id},
                             }}))
        await s.commit()
        monkeypatch.setattr(audience_backfill, "session_factory", sessions)
        assert (await audience_backfill.backfill())["proven"] >= 1
        await s.refresh(proven)
        assert proven.personal_dialog_started_at is None
        assert (await audience_backfill.backfill(apply=True))["proven"] >= 1
        await s.refresh(proven)
        assert proven.personal_dialog_started_at == earlier
        assert proven.unsubscribed_at == now and proven.consent_status == "unsubscribed"
        for excluded in (callback_only, mismatched_chat, group_only, expired_evidence, never_started):
            await s.refresh(excluded)
            assert excluded.personal_dialog_started_at is None


async def test_backfill_advances_over_inbox_windows_without_private_evidence(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions, _, bot_id, _ = audience_db
    async with sessions() as s:
        contact = Contact(bot_id=bot_id, telegram_id=601, bot_started=True)
        s.add(contact)
        s.add_all([InboxEvent(bot_id=bot_id, source_key=f"bot:{bot_id}", update_id=2000 + n,
                             payload={"callback_query": {"from": {"id": 601}}}) for n in range(501)])
        await s.flush()
        s.add(InboxEvent(bot_id=bot_id, source_key=f"bot:{bot_id}", update_id=3000, payload={
            "message": {"from": {"id": 601}, "chat": {"type": "private", "id": 601}},
        }))
        await s.commit()
        monkeypatch.setattr(audience_backfill, "session_factory", sessions)
        result = await audience_backfill.backfill(apply=True)
        assert result["event_batches"] >= 2
        await s.refresh(contact)
        assert contact.personal_dialog_started_at is not None


@pytest.mark.parametrize("started_before_join", [False, True])
async def test_join_request_records_source_without_granting_dialog_access(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch, started_before_join: bool,
) -> None:
    from gramly_welcome import processor

    sessions, owner_id, bot_id, channel_id = audience_db
    monkeypatch.setattr(processor, "_join_request_greetings_enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(processor, "channel_approval_enabled", AsyncMock(return_value=False))
    async with sessions() as session:
        channel = await session.get(Channel, channel_id)
        bot = await session.get(ManagedBot, bot_id)
        assert channel is not None and bot is not None
        if started_before_join:
            await private_message(session, bot_id, 807, "/start")
        await process_event(session, InboxEvent(bot_id=bot_id, update_id=1807, payload={
            "chat_join_request": {"from": {"id": 807},
                                  "chat": {"id": channel.telegram_id, "type": "channel"},
                                  "date": int(datetime.now(UTC).timestamp()), "user_chat_id": 1807},
        }))
        await session.commit()
        contact = await session.scalar(select(Contact).where(Contact.bot_id == bot_id, Contact.telegram_id == 807))
        assert contact is not None and contact.source_channel_id == channel_id
        assert contact.bot_started is started_before_join
        assert contact_reachable(bot, contact)
        user = cast(CurrentWebUser, SimpleNamespace(auth=SimpleNamespace(owner=SimpleNamespace(id=owner_id))))
        found = await audience(user=user, session=session, bot_id=bot_id, source_channel_id=channel_id,
                               status_filter="all", q="", page=1)
        assert found["total"] == 1
        await private_message(session, bot_id, 807, "/start")
        await session.commit()
        await session.refresh(contact)
        assert contact.source_channel_id == channel_id and contact_reachable(bot, contact)
        active = await audience(user=user, session=session, bot_id=bot_id, source_channel_id=channel_id,
                                status_filter="active", q="", page=1)
        assert active["total"] == 1
        assert await session.scalar(select(func.count(SubscriberChallenge.id)).where(
            SubscriberChallenge.bot_id == bot_id)) == 0
        other = Channel(connection_enabled=True, is_active=True, bot_id=bot_id,
                        telegram_id=channel.telegram_id - 10000000000, title="Other test channel")
        session.add(other)
        await session.flush()
        await processor._upsert_contact(session, bot_id, {"id": 807}, source_channel_id=other.id)
        await session.commit()
        await session.refresh(contact)
        assert contact.source_channel_id == channel_id  # Keep the first known acquisition source.


async def test_disabling_captcha_during_worker_wait_cancels_queued_notice(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gramly_welcome.config import Settings
    from gramly_welcome.crypto import TokenKeyring
    from gramly_welcome.rate_limit import TelegramRateLimiter
    from gramly_welcome.workers import delivery

    sessions, owner_id, bot_id, _ = audience_db
    async with sessions() as session:
        await set_audience_captcha(session, owner_id=owner_id, bot_id=bot_id, enabled=True)
        await session.commit()
        await private_message(session, bot_id, 808, "/start")
        await session.commit()
        message = await session.scalar(select(ClientMessage).where(ClientMessage.bot_id == bot_id))
        assert message is not None and message.payload["kind"] == "captcha"
        message.status, message.lease_owner = "processing", "test-worker"
        message.attempts = 1
        message_id = message.id
        await session.commit()

    async def disable_captcha(*_args: Any, **_kwargs: Any) -> bool:
        async with sessions() as session:
            await set_audience_captcha(session, owner_id=owner_id, bot_id=bot_id, enabled=False)
            await session.commit()
        return True

    send = AsyncMock()
    monkeypatch.setattr(delivery, "session_factory", sessions)
    monkeypatch.setattr(delivery, "send_client_notice", send)
    await delivery._process_client_message(
        message_id, "test-worker", cast(Settings, SimpleNamespace(max_attempts=3)),
        cast(TelegramRateLimiter, SimpleNamespace(acquire=disable_captcha)),
        cast(TokenKeyring, SimpleNamespace()),
    )
    send.assert_not_awaited()
    async with sessions() as session:
        cancelled = await session.get(ClientMessage, message_id)
        assert cancelled is not None and cancelled.status == "cancelled"
        assert cancelled.sent_at is None and cancelled.lease_owner is None
        assert cancelled.error == "captcha_not_required"


async def test_custom_captcha_settings_are_owned_revisioned_and_validated(audience_db: Fixture) -> None:
    from gramly_welcome.owner_repository import AudienceCaptchaConflictError

    sessions, owner_id, bot_id, _ = audience_db
    async with sessions() as session:
        bot = await set_audience_captcha(session, owner_id=owner_id, bot_id=bot_id, enabled=True,
            text=" Подтвердите <18+> ", button_text=" Мне есть 18 лет ", revision=0)
        assert bot is not None
        await session.commit()
        assert bot.audience_captcha_text == "Подтвердите <18+>"
        assert bot.audience_captcha_button_text == "Мне есть 18 лет" and bot.audience_captcha_revision == 1
        assert await set_audience_captcha(session, owner_id=owner_id + 1, bot_id=bot_id, enabled=False) is None
        with pytest.raises(AudienceCaptchaConflictError):
            await set_audience_captcha(session, owner_id=owner_id, bot_id=bot_id, enabled=False, revision=0)
        await set_audience_captcha(session, owner_id=owner_id, bot_id=bot_id, enabled=False, revision=1)
        await session.commit()
        assert bot.audience_captcha_revision == 2 and bot.audience_captcha_button_text == "Мне есть 18 лет"
        with pytest.raises(ValueError):
            await set_audience_captcha(session, owner_id=owner_id, bot_id=bot_id, enabled=False, text="   ")
        with pytest.raises(ValueError):
            await set_audience_captcha(session, owner_id=owner_id, bot_id=bot_id, enabled=False, button_text="x" * 65)


@pytest.mark.parametrize("captcha", [False, True])
async def test_join_captcha_is_optional_and_confirmation_is_bound_and_idempotent(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch, captcha: bool,
) -> None:
    from gramly_welcome import join_activation, processor
    from gramly_welcome.join_activation import build_activation_token
    from gramly_welcome.models import JoinRequest, JoinRequestActivation

    sessions, owner_id, bot_id, channel_id = audience_db
    monkeypatch.setattr(processor, "_join_request_greetings_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(processor, "channel_approval_enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(join_activation, "channel_approval_enabled", AsyncMock(return_value=False))
    direct, confirmed = AsyncMock(return_value=None), AsyncMock(return_value=None)
    monkeypatch.setattr(processor, "schedule_content_flow", direct)
    monkeypatch.setattr(join_activation, "schedule_content_flow", confirmed)
    async with sessions() as session:
        bot = await set_audience_captcha(session, owner_id=owner_id, bot_id=bot_id, enabled=captcha,
            text="Вход для людей", button_text="Я человек")
        channel = await session.get(Channel, channel_id)
        assert bot is not None and channel is not None
        bot.auto_approve = True
        await session.commit()
        await process_event(session, InboxEvent(bot_id=bot_id, update_id=2809, payload={"chat_join_request": {
            "from": {"id": 809}, "chat": {"id": channel.telegram_id, "type": "channel"},
            "date": int(datetime.now(UTC).timestamp()), "user_chat_id": 2809,
        }}))
        await session.commit()
        contact = await session.scalar(select(Contact).where(Contact.bot_id == bot_id, Contact.telegram_id == 809))
        request = await session.scalar(select(JoinRequest).where(JoinRequest.bot_id == bot_id))
        activation = await session.scalar(select(JoinRequestActivation).where(JoinRequestActivation.bot_id == bot_id))
        assert contact is not None and request is not None and contact.source_channel_id == channel_id
        assert not contact.bot_started and contact.personal_dialog_started_at is None
        if not captcha:
            assert activation is None and contact_reachable(bot, contact)
            direct.assert_awaited_once()
            assert direct.await_args is not None and direct.await_args.kwargs["target_chat_id"] == 2809
            return
        assert activation is not None and not contact_reachable(bot, contact)
        direct.assert_awaited_once()
        assert direct.await_args is not None and direct.await_args.kwargs["target_chat_id"] == 2809
        token = build_activation_token(activation.public_id, bot.path_secret)
        for uid, supplied in [(810, token), (809, token[:-1] + "!")]:
            await process_event(session, InboxEvent(bot_id=bot_id, update_id=uid, payload={
                "callback_query": {"from": {"id": uid}, "data": f"join:{supplied}"}}))
        await session.commit()
        confirmed.assert_not_awaited()
        for update_id in [3809, 4809]:
            await process_event(session, InboxEvent(bot_id=bot_id, update_id=update_id, payload={
                "callback_query": {"from": {"id": 809}, "data": f"join:{token}"}}))
            await session.commit()
        await session.refresh(contact)
        await session.refresh(activation)
        assert activation.status == "granted" and contact_reachable(bot, contact)
        assert not contact.bot_started and contact.personal_dialog_started_at is None
        confirmed.assert_awaited_once()
        assert confirmed.await_args is not None and confirmed.await_args.kwargs["target_chat_id"] == 2809


async def test_temporary_long_greeting_sends_fitting_prefix_without_changing_published_flow(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gramly_welcome import flow_delivery
    from gramly_welcome.models import DeliveryOperation

    sessions, _, bot_id, channel_id = audience_db
    monkeypatch.setattr(flow_delivery, "choose_ad", AsyncMock(return_value=None))
    async with sessions() as session:
        bot = await session.get(ManagedBot, bot_id)
        assert bot is not None
        contact = Contact(bot_id=bot_id, telegram_id=811)
        flow = ContentFlow(bot_id=bot_id, name="Long greeting", kind="welcome", assignment_mode="all")
        session.add_all([contact, flow])
        await session.flush()
        version = ContentFlowVersion(flow_id=flow.id, version=1, status="published",
            author_telegram_id=1, first_delay_seconds=0)
        session.add(version)
        await session.flush()
        steps = [ContentStep(version_id=version.id, position=i, payload={"type": "text", "text": str(i)},
                             delay_after_seconds=delay) for i, delay in enumerate([200, 100, 0])]
        session.add_all(steps)
        await session.flush()
        delivery_id = await flow_delivery.schedule_content_flow(session, bot=bot, channel_id=channel_id,
            contact_id=contact.id, event_key="long-prefix", target_chat_id=2811,
            target_expires_at=datetime.now(UTC) + timedelta(minutes=5), max_timeline_seconds=240)
        assert delivery_id is not None
        operations = list(await session.scalars(select(DeliveryOperation).where(
            DeliveryOperation.flow_delivery_id == delivery_id).order_by(DeliveryOperation.position)))
        assert [op.step_id for op in operations] == [steps[0].id, steps[1].id]
        assert (operations[1].due_at - operations[0].due_at).total_seconds() == 200
        assert await session.scalar(select(func.count(ContentStep.id)).where(ContentStep.version_id == version.id)) == 3
