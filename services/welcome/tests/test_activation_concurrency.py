"""Real isolated PostgreSQL lock schedules; Telegram/provider work is never executed."""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_automatic_audience_postgres import Fixture
from test_automatic_audience_postgres import audience_db as audience_db
from test_captcha_independent_greetings import callback, join, prepare

from gramly_welcome import audience, flow_delivery, join_activation, processor
from gramly_welcome.join_activation import (
    build_activation_token,
    create_or_refresh_activation,
    grant_activation,
    load_activation_context,
)
from gramly_welcome.models import (
    Channel,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    FlowDelivery,
    InboxEvent,
    JoinRequest,
    JoinRequestActivation,
    ManagedBot,
    Owner,
    SubscriberChallenge,
    WelcomeMessageVersion,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required"),
]


class Subject(NamedTuple):
    actor: int
    public_id: uuid.UUID
    channel_id: int


class WatchSession(AsyncSession):
    shared_barrier: asyncio.Barrier | None = None
    channel_acquired: asyncio.Event | None = None
    resume: asyncio.Event | None = None
    batch_attempted: asyncio.Event | None = None
    fence_attempted: asyncio.Event | None = None

    async def refresh(self, instance: object, *args: Any, **kwargs: Any) -> None:
        if isinstance(instance, ManagedBot) and self.fence_attempted is not None:
            self.fence_attempted.set()
        await super().refresh(instance, *args, **kwargs)
        if isinstance(instance, ManagedBot) and self.shared_barrier is not None:
            barrier, self.shared_barrier = self.shared_barrier, None
            await barrier.wait()

    async def get(self, *args: Any, **kwargs: Any) -> Any:
        row = await super().get(*args, **kwargs)
        if args[0] is Channel and kwargs.get("with_for_update") and self.channel_acquired is not None:
            self.channel_acquired.set()
            if self.resume is not None:
                await self.resume.wait()
        return row

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        if self.batch_attempted is not None:
            sql = str(args[0].compile(dialect=self.get_bind().dialect))
            if sql.startswith("SELECT channel.id") and ("FOR UPDATE" in sql or "FOR NO KEY UPDATE" in sql):
                self.batch_attempted.set()
                self.batch_attempted = None
        return await super().execute(*args, **kwargs)


async def bounded(session: AsyncSession) -> None:
    await session.execute(text("SET LOCAL statement_timeout = '3s'"))


async def subjects(
    fixture: Fixture, monkeypatch: pytest.MonkeyPatch, *, same_actor: bool = False, published: bool = True
) -> list[Subject]:
    sessions, _, bot_id, channel_id = fixture
    if published:
        await prepare(fixture, monkeypatch)
    else:
        monkeypatch.setattr(processor, "_join_request_greetings_enabled", AsyncMock(return_value=False))
        monkeypatch.setattr(processor, "channel_approval_enabled", AsyncMock(return_value=False))
        monkeypatch.setattr(flow_delivery, "choose_ad", AsyncMock(return_value=None))
    monkeypatch.setattr(join_activation, "channel_approval_enabled", AsyncMock(return_value=False))
    result = []
    async with sessions() as session, session.begin():
        bot = await session.get(ManagedBot, bot_id)
        original = await session.get(Channel, channel_id)
        assert bot and original
        bot.audience_captcha_enabled = True
        bot.audience_captcha_enabled_at = datetime.now(UTC) - timedelta(days=1)
        contact = None
        for index in range(2):
            channel = (
                original
                if index == 0
                else Channel(
                    bot_id=bot_id,
                    telegram_id=original.telegram_id - 1,
                    title="Other",
                    is_active=True,
                    connection_enabled=True,
                )
            )
            session.add(channel)
            if contact is None or not same_actor:
                contact = Contact(bot_id=bot_id, telegram_id=900 + index, delivery_status="live")
                session.add(contact)
            await session.flush()
            request = JoinRequest(
                bot_id=bot_id,
                channel_id=channel.id,
                contact_id=contact.id,
                telegram_update_id=100 + index,
                user_chat_id=1000000 + contact.telegram_id,
                message_window_expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
            session.add(request)
            await session.flush()
            activation = await create_or_refresh_activation(
                session, request_id=request.id, bot=bot, contact_id=contact.id, now=datetime.now(UTC)
            )
            result.append(Subject(contact.telegram_id, activation.public_id, channel.id))
    return result


def private_event(bot_id: int, actor: int, update_id: int = 500) -> InboxEvent:
    return InboxEvent(
        bot_id=bot_id,
        update_id=update_id,
        payload={
            "message": {"from": {"id": actor}, "chat": {"id": actor, "type": "private"}, "text": "/start"}
        },
    )


async def test_two_private_recoveries_share_bot_fence_and_do_not_upgrade(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, _, bot_id, _ = audience_db
    actors = await subjects(audience_db, monkeypatch)
    watched = async_sessionmaker(sessions.kw["bind"], class_=WatchSession, expire_on_commit=False)
    barrier = asyncio.Barrier(2)

    async def run(subject: Subject) -> None:
        async with watched() as session, session.begin():
            await bounded(session)
            session.shared_barrier = barrier
            await processor.process_event(session, private_event(bot_id, subject.actor))

    await asyncio.wait_for(asyncio.gather(*(run(subject) for subject in actors)), 8)
    async with sessions() as session, session.begin():
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 2
        )
        for subject in actors:
            await processor.process_event(session, private_event(bot_id, subject.actor, 501))
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 2
        )


@pytest.mark.parametrize("consumer", ["api", "urgent", "native", "join"])
async def test_multi_channel_private_recovery_waits_before_contact_for_other_consumer(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch, consumer: str
) -> None:
    sessions, _, bot_id, _ = audience_db
    actors = await subjects(audience_db, monkeypatch, same_actor=True)
    target = actors[-1]
    if consumer == "urgent":
        async with sessions() as session, session.begin():
            await session.execute(
                update(Contact)
                .where(Contact.bot_id == bot_id)
                .values(consent_status="active", consented_at=datetime.now(UTC))
            )
    watched = async_sessionmaker(sessions.kw["bind"], class_=WatchSession, expire_on_commit=False)
    channel_held, release, batch_waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_upsert = processor._upsert_contact

    async def pause_join(session: AsyncSession, *args: Any, **kwargs: Any) -> int:
        if session.info.get("pause_join"):
            channel_held.set()
            await release.wait()
        return await real_upsert(session, *args, **kwargs)

    if consumer == "join":
        monkeypatch.setattr(processor, "_upsert_contact", pause_join)

    async def competing() -> None:
        async with watched() as session, session.begin():
            await bounded(session)
            session.channel_acquired, session.resume = channel_held, release
            if consumer == "join":
                session.info["pause_join"] = True
                channel = await session.get(Channel, target.channel_id)
                assert channel
                await join(session, bot_id, channel.telegram_id, update_id=777, user_id=target.actor)
            elif consumer == "native":
                activation = await session.scalar(
                    select(JoinRequestActivation).where(JoinRequestActivation.public_id == target.public_id)
                )
                bot = await session.get(ManagedBot, bot_id)
                assert activation and bot
                token = build_activation_token(activation.public_id, bot.path_secret)
                await callback(session, bot_id, token, user_id=target.actor)
            else:
                context = await load_activation_context(session, public_id=target.public_id, for_update=True)
                assert context
                await grant_activation(
                    session, context=context, event_key="consumer", persistent_write=consumer == "api"
                )

    async def private() -> None:
        async with watched() as session, session.begin():
            await bounded(session)
            session.batch_attempted = batch_waiting
            await processor.process_event(session, private_event(bot_id, target.actor))

    first = asyncio.create_task(competing())
    second = None
    try:
        await asyncio.wait_for(channel_held.wait(), 3)
        if consumer == "join":
            async with sessions() as probe:
                with pytest.raises(DBAPIError) as locked:
                    await probe.scalar(
                        select(Channel.id).where(Channel.id == target.channel_id).with_for_update(nowait=True)
                    )
                assert getattr(locked.value.orig, "sqlstate", None) == "55P03"
                await probe.rollback()
        second = asyncio.create_task(private())
        await asyncio.wait_for(batch_waiting.wait(), 3)
        # The other transaction holds Channel, not Contact. Private must not hold Contact while waiting.
        async with sessions() as probe, probe.begin():
            assert await probe.scalar(
                select(Contact.id)
                .where(Contact.bot_id == bot_id, Contact.telegram_id == target.actor)
                .with_for_update(nowait=True)
            )
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 8)
    finally:
        release.set()
        for task in (first, second):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (first, second) if task is not None), return_exceptions=True)
    async with sessions() as session:
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 2
        )
        assert (
            await session.scalar(
                select(func.count(Contact.id)).where(Contact.bot_id == bot_id, Contact.bot_started.is_(True))
            )
            == 1
        )


@pytest.mark.parametrize("field", ["display_name", "owner_id"])
async def test_shared_activation_fence_blocks_nonkey_config_and_ownership_writes(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    sessions, _, bot_id, _ = audience_db
    actors = await subjects(audience_db, monkeypatch)
    async with sessions() as session, session.begin():
        extra = Owner(telegram_id=-(uuid.uuid4().int % 1_000_000_000))
        session.add(extra)
        await session.flush()
        extra_id = extra.id
    change = (
        update(ManagedBot)
        .where(ManagedBot.id == bot_id)
        .values(**{field: extra_id if field == "owner_id" else "changed"})
    )

    async def writer() -> str:
        async with sessions() as session:
            await bounded(session)
            await session.execute(text("SET LOCAL lock_timeout = '100ms'"))
            try:
                await session.execute(change)
            except DBAPIError as exc:
                state = str(getattr(exc.orig, "sqlstate", None))
                await session.rollback()
                return state
            await session.rollback()
            return "write_was_not_fenced"

    try:
        async with sessions() as session, session.begin():
            await bounded(session)
            assert await load_activation_context(session, public_id=actors[0].public_id, for_update=True)
            assert await asyncio.wait_for(writer(), 3) == "55P03"
        # The same non-key write works once the shared ownership fence ends.
        async with sessions() as session, session.begin():
            await bounded(session)
            await session.execute(change)
            await session.rollback()
    finally:
        async with sessions() as session, session.begin():
            await session.execute(delete(Owner).where(Owner.id == extra_id))


@pytest.mark.parametrize("private", [False, True])
async def test_parallel_legacy_adoption_serializes_without_exclusive_bot_upgrade(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch, private: bool
) -> None:
    sessions, _, bot_id, _ = audience_db
    actors = await subjects(audience_db, monkeypatch, published=False)
    async with sessions() as session, session.begin():
        session.add(
            WelcomeMessageVersion(
                bot_id=bot_id,
                version=1,
                author_telegram_id=1,
                payload={"type": "text", "text": "Legacy"},
                is_active=True,
            )
        )
    watched = async_sessionmaker(sessions.kw["bind"], class_=WatchSession, expire_on_commit=False)
    barrier, adoption = asyncio.Barrier(2), asyncio.Barrier(2)
    real_adopt = flow_delivery._legacy_welcome_flow

    async def adopt(session: AsyncSession, bot: ManagedBot) -> tuple[ContentFlow, ContentFlowVersion] | None:
        await adoption.wait()
        return await real_adopt(session, bot)

    monkeypatch.setattr(flow_delivery, "_legacy_welcome_flow", adopt)

    async def run(subject: Subject) -> None:
        async with watched() as session, session.begin():
            await bounded(session)
            session.shared_barrier = barrier
            if private:
                await processor.process_event(session, private_event(bot_id, subject.actor))
            else:
                channel = await session.get(Channel, subject.channel_id)
                assert channel
                await join(
                    session, bot_id, channel.telegram_id, update_id=subject.actor, user_id=subject.actor
                )

    await asyncio.wait_for(asyncio.gather(*(run(subject) for subject in actors)), 8)
    async with sessions() as session:
        assert (
            await session.scalar(select(func.count(ContentFlow.id)).where(ContentFlow.bot_id == bot_id)) == 1
        )
        assert (
            await session.scalar(
                select(func.count(ContentFlowVersion.id))
                .join(ContentFlow)
                .where(ContentFlow.bot_id == bot_id)
            )
            == 1
        )
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 2
        )


@pytest.mark.parametrize("captcha", [False, True])
@pytest.mark.parametrize("old_status", ["dead", "blocked"])
async def test_genuine_private_start_refreshes_preloaded_dead_or_blocked_contact(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch, captcha: bool, old_status: str
) -> None:
    sessions, _, bot_id, _ = audience_db
    actor = (await subjects(audience_db, monkeypatch))[0]
    async with sessions() as session, session.begin():
        await session.execute(
            update(ManagedBot).where(ManagedBot.id == bot_id).values(audience_captcha_enabled=captcha)
        )
        await session.execute(
            update(Contact)
            .where(Contact.bot_id == bot_id, Contact.telegram_id == actor.actor)
            .values(
                delivery_status="dead" if old_status == "dead" else "live",
                consent_status="blocked" if old_status == "blocked" else "none",
            )
        )
        await processor.process_event(session, private_event(bot_id, actor.actor))
        contact = await session.scalar(
            select(Contact).where(Contact.bot_id == bot_id, Contact.telegram_id == actor.actor)
        )
        assert contact and contact.delivery_status == "live" and contact.consent_status == "none"
        assert contact.bot_started and contact.personal_dialog_started_at is not None
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 1
        )


async def test_native_actor_and_bot_filters_prevent_foreign_context_locks_and_grants(
    audience_db: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions, _, bot_id, _ = audience_db
    actor = (await subjects(audience_db, monkeypatch))[0]
    async with sessions() as session, session.begin():
        activation = await session.scalar(
            select(JoinRequestActivation).where(JoinRequestActivation.public_id == actor.public_id)
        )
        bot = await session.get(ManagedBot, bot_id)
        assert activation and bot
        token = build_activation_token(activation.public_id, bot.path_secret)
        assert (
            await load_activation_context(
                session,
                public_id=actor.public_id,
                for_update=True,
                bot_id=bot_id + 1000000,
                telegram_id=actor.actor,
            )
            is None
        )
        assert (
            await load_activation_context(
                session,
                public_id=actor.public_id,
                for_update=True,
                bot_id=bot_id,
                telegram_id=actor.actor + 1000000,
            )
            is None
        )
        await callback(session, bot_id, token, user_id=actor.actor + 1000000)
        assert activation.granted_at is None
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 0
        )


@pytest.mark.parametrize("marker", ["inactive", "draft", "selected_other_channel"])
async def test_legacy_recheck_never_revives_intent_or_bypasses_channel_assignment(
    audience_db: Fixture,
    monkeypatch: pytest.MonkeyPatch,
    marker: str,
) -> None:
    sessions, _, bot_id, _ = audience_db
    actor = (await subjects(audience_db, monkeypatch))[0]
    async with sessions() as session, session.begin():
        legacy = WelcomeMessageVersion(
            bot_id=bot_id,
            version=1,
            author_telegram_id=1,
            payload={"type": "text", "text": "Legacy"},
            is_active=True,
        )
        session.add(legacy)
        await session.flush()
        flow = await session.scalar(select(ContentFlow).where(ContentFlow.bot_id == bot_id))
        version = await session.scalar(
            select(ContentFlowVersion).join(ContentFlow).where(ContentFlow.bot_id == bot_id)
        )
        assert flow and version
        version.legacy_version_id = legacy.id
        if marker == "inactive":
            flow.is_active = False
        elif marker == "draft":
            version.status = "draft"
        else:
            flow.assignment_mode = "selected"
        await session.flush()
        await processor.process_event(session, private_event(bot_id, actor.actor))
        assert (
            await session.scalar(select(func.count(ContentFlow.id)).where(ContentFlow.bot_id == bot_id)) == 1
        )
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 0
        )


async def test_external_approval_diagnostic_takes_writer_fence_before_channel_contact(
    audience_db: Fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions, _, bot_id, _ = audience_db
    actor = (await subjects(audience_db, monkeypatch))[0]
    async with sessions() as session, session.begin():
        channel = await session.get(Channel, actor.channel_id)
        assert channel
        telegram_channel = channel.telegram_id
        await join(session, bot_id, telegram_channel, update_id=777, user_id=actor.actor)
    watched = async_sessionmaker(sessions.kw["bind"], class_=WatchSession, expire_on_commit=False)
    attempted = asyncio.Event()

    async def diagnostic() -> None:
        async with watched() as session, session.begin():
            await bounded(session)
            session.fence_attempted = attempted
            await processor.process_event(
                session,
                InboxEvent(
                    bot_id=bot_id,
                    update_id=778,
                    payload={
                        "chat_member": {
                            "chat": {"id": telegram_channel, "type": "channel"},
                            "from": {"id": 1000000, "is_bot": True},
                            "old_chat_member": {"status": "left", "user": {"id": actor.actor}},
                            "new_chat_member": {"status": "member", "user": {"id": actor.actor}},
                        }
                    },
                ),
            )

    task = None
    try:
        async with sessions() as blocker, blocker.begin():
            await bounded(blocker)
            await blocker.scalar(
                select(ManagedBot.id).where(ManagedBot.id == bot_id).with_for_update(read=True)
            )
            task = asyncio.create_task(diagnostic())
            await asyncio.wait_for(attempted.wait(), 2)
            await asyncio.sleep(0.02)
            assert not task.done()
            async with sessions() as probe, probe.begin():
                assert await probe.scalar(
                    select(Channel.id).where(Channel.id == actor.channel_id).with_for_update(nowait=True)
                )
                assert await probe.scalar(
                    select(Contact.id)
                    .where(Contact.bot_id == bot_id, Contact.telegram_id == actor.actor)
                    .with_for_update(nowait=True)
                )
        await asyncio.wait_for(task, 4)
    finally:
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
    async with sessions() as session:
        bot = await session.get(ManagedBot, bot_id)
        assert bot and f"external_approval:{actor.channel_id}" in bot.delivery_issues


@pytest.mark.parametrize("entry", ["plain", "plain_source_changed", "sub", "consent"])
async def test_contact_channel_foreign_keys_do_not_deadlock_context_consumer(
    audience_db: Fixture,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
) -> None:
    sessions, _, bot_id, _ = audience_db
    actors = await subjects(audience_db, monkeypatch, same_actor=True)
    async with sessions() as session, session.begin():
        bot = await session.get(ManagedBot, bot_id)
        assert bot
        for index, subject in enumerate(actors):
            channel = await session.get(Channel, subject.channel_id)
            assert channel
            await join(session, bot_id, channel.telegram_id, update_id=700 + index, user_id=subject.actor)
        target = actors[0] if entry == "plain" else actors[-1]
        activation = await session.scalar(
            select(JoinRequestActivation)
            .join(JoinRequest)
            .where(JoinRequestActivation.bot_id == bot_id, JoinRequest.channel_id == target.channel_id)
        )
        contact = await session.scalar(
            select(Contact).where(Contact.bot_id == bot_id, Contact.telegram_id == target.actor)
        )
        assert activation and activation.delivery_id is not None and contact
        public_id = activation.public_id
        actor_event = private_event(bot_id, target.actor)
        if entry == "sub":
            step = await session.scalar(
                select(ContentStep)
                .join(ContentFlowVersion)
                .join(ContentFlow)
                .where(ContentFlow.bot_id == bot_id)
            )
            assert step
            token = audience.build_subscribe_token(step.id, target.channel_id, bot.path_secret)
            actor_event.payload["message"]["text"] = "/start " + token
        if entry == "consent":
            contact.bot_started = True
            contact.personal_dialog_started_at = datetime.now(UTC)
            challenge = await audience.create_challenge(
                session, bot_id=bot_id, contact_id=contact.id, channel_id=target.channel_id
            )
            actor_event = InboxEvent(
                bot_id=bot_id,
                update_id=800,
                payload={
                    "callback_query": {
                        "from": {"id": target.actor},
                        "data": f"consent:{challenge.public_token}:{challenge.answer}",
                    }
                },
            )
    watched = async_sessionmaker(sessions.kw["bind"], class_=WatchSession, expire_on_commit=False)
    before_upsert, allow_upsert = asyncio.Event(), asyncio.Event()
    contact_held, channel_held, allow_fk = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_upsert = processor._upsert_contact

    async def upsert(session: AsyncSession, *args: Any, **kwargs: Any) -> int:
        if session.info.get("fk_actor") and entry == "plain_source_changed":
            before_upsert.set()
            await allow_upsert.wait()
        result = await real_upsert(session, *args, **kwargs)
        if session.info.get("fk_actor"):
            contact_held.set()
            await allow_fk.wait()
        return result

    monkeypatch.setattr(processor, "_upsert_contact", upsert)

    async def actor() -> None:
        async with watched() as session, session.begin():
            await bounded(session)
            session.info["fk_actor"] = True
            await processor.process_event(session, actor_event)

    async def consumer() -> None:
        async with watched() as session, session.begin():
            await bounded(session)
            session.channel_acquired = channel_held
            assert await load_activation_context(session, public_id=public_id, for_update=True)

    first = asyncio.create_task(actor())
    second = None
    try:
        if entry == "plain_source_changed":
            await asyncio.wait_for(before_upsert.wait(), 3)
            async with sessions() as session, session.begin():
                await session.execute(
                    update(Contact)
                    .where(Contact.bot_id == bot_id, Contact.telegram_id == target.actor)
                    .values(source_channel_id=target.channel_id)
                )
            allow_upsert.set()
        await asyncio.wait_for(contact_held.wait(), 3)
        second = asyncio.create_task(consumer())
        await asyncio.wait_for(channel_held.wait(), 3)
        allow_fk.set()
        await asyncio.wait_for(asyncio.gather(first, second), 8)
    finally:
        allow_upsert.set()
        allow_fk.set()
        for task in (first, second):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (first, second) if task is not None), return_exceptions=True)
    async with sessions() as session:
        contact = await session.scalar(
            select(Contact).where(Contact.bot_id == bot_id, Contact.telegram_id == target.actor)
        )
        assert contact and contact.source_channel_id == target.channel_id
        if entry.startswith("plain"):
            fresh_challenge = await session.scalar(
                select(SubscriberChallenge).where(SubscriberChallenge.bot_id == bot_id)
            )
            assert fresh_challenge and fresh_challenge.source_channel_id == target.channel_id
        else:
            assert contact.consent_status == "active"
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 2
        )


@pytest.mark.parametrize("persistent_write", [False, True])
@pytest.mark.parametrize("state", ["blocked", "unsubscribed", "dead"])
async def test_warm_activation_session_refreshes_locked_contact_before_grant(
    audience_db: Fixture,
    monkeypatch: pytest.MonkeyPatch,
    persistent_write: bool,
    state: str,
) -> None:
    sessions, _, bot_id, _ = audience_db
    actor = (await subjects(audience_db, monkeypatch))[0]
    async with sessions() as warm:
        original = await load_activation_context(warm, public_id=actor.public_id)
        assert (
            original
            and original.contact.consent_status == "none"
            and original.contact.delivery_status == "live"
        )
        await warm.commit()  # API's real probe boundary with expire_on_commit=False.
        values: dict[str, Any] = {"delivery_status": "dead"} if state == "dead" else {"consent_status": state}
        if state == "unsubscribed":
            values["unsubscribed_at"] = datetime.now(UTC)
        async with sessions() as concurrent, concurrent.begin():
            await concurrent.execute(
                update(Contact).where(Contact.id == original.contact.id).values(**values)
            )
        locked = await load_activation_context(warm, public_id=actor.public_id, for_update=True)
        assert locked and locked.contact is original.contact
        for field, value in values.items():
            assert getattr(locked.contact, field) == value
        assert (
            await grant_activation(
                warm, context=locked, event_key="warm-session", persistent_write=persistent_write
            )
            is None
        )
        await warm.commit()
    async with sessions() as session:
        contact = await session.scalar(
            select(Contact).where(Contact.bot_id == bot_id, Contact.telegram_id == actor.actor)
        )
        assert contact and not contact.bot_started
        assert (
            await session.scalar(select(func.count(FlowDelivery.id)).where(FlowDelivery.bot_id == bot_id))
            == 0
        )


async def test_warm_activation_session_refreshes_paused_request_and_latest_target(
    audience_db: Fixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions, _, bot_id, _ = audience_db
    actor = (await subjects(audience_db, monkeypatch))[0]
    monkeypatch.setattr(join_activation, "channel_approval_enabled", AsyncMock(return_value=True))
    async with sessions() as session, session.begin():
        await session.execute(update(ManagedBot).where(ManagedBot.id == bot_id).values(auto_approve=True))
        await session.execute(update(Channel).where(Channel.id == actor.channel_id).values(auto_approve=True))
        await session.execute(
            update(JoinRequest)
            .where(JoinRequest.channel_id == actor.channel_id)
            .values(status="scheduled", due_at=datetime.now(UTC))
        )
    async with sessions() as warm:
        original = await load_activation_context(warm, public_id=actor.public_id)
        assert original and original.request.status == "scheduled"
        request_id = original.request.id
        await warm.commit()
        expires = datetime.now(UTC) + timedelta(minutes=5)
        async with sessions() as concurrent, concurrent.begin():
            await concurrent.execute(
                update(JoinRequest)
                .where(JoinRequest.id == request_id)
                .values(
                    status="pending",
                    due_at=None,
                    error="channel_auto_approve_paused",
                    user_chat_id=2000900,
                    message_window_expires_at=expires,
                )
            )
        locked = await load_activation_context(warm, public_id=actor.public_id, for_update=True)
        assert locked and locked.request is original.request
        assert locked.request.status == "pending" and locked.request.due_at is None
        assert (
            locked.request.error == "channel_auto_approve_paused" and locked.request.user_chat_id == 2000900
        )
        assert locked.request.message_window_expires_at == expires
        delivery_id = await grant_activation(
            warm, context=locked, event_key="warm-request", persistent_write=False
        )
        assert delivery_id is not None
        await warm.commit()
    async with sessions() as session:
        request = await session.get(JoinRequest, request_id)
        delivery = await session.get(FlowDelivery, delivery_id)
        assert request and request.status == "pending" and request.due_at is None
        assert delivery and delivery.target_chat_id == 2000900


@pytest.mark.parametrize("mutation", ["update", "delete"])
async def test_channel_fence_excludes_state_writers_allows_fk_and_never_upgrades_during_grant(
    audience_db: Fixture,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    sessions, _, bot_id, _ = audience_db
    actor = (await subjects(audience_db, monkeypatch))[0]
    monkeypatch.setattr(join_activation, "channel_approval_enabled", AsyncMock(return_value=True))
    acquired, release = asyncio.Event(), asyncio.Event()

    async def foreign_key_holder() -> None:
        async with sessions() as session, session.begin():
            await bounded(session)
            assert await session.scalar(
                select(Channel.id)
                .where(Channel.id == actor.channel_id)
                .with_for_update(read=True, key_share=True)
            )
            acquired.set()
            await release.wait()

    async def state_writer() -> str:
        async with sessions() as session:
            await bounded(session)
            await session.execute(text("SET LOCAL lock_timeout = '100ms'"))
            statement = (
                update(Channel).where(Channel.id == actor.channel_id).values(title="changed")
                if mutation == "update"
                else delete(Channel).where(Channel.id == actor.channel_id)
            )
            try:
                await session.execute(statement)
            except DBAPIError as exc:
                state = str(getattr(exc.orig, "sqlstate", None))
                await session.rollback()
                return state
            await session.rollback()
            return "state_write_was_not_fenced"

    task = None
    try:
        async with sessions() as session, session.begin():
            await bounded(session)
            context = await load_activation_context(session, public_id=actor.public_id, for_update=True)
            assert context
            task = asyncio.create_task(foreign_key_holder())
            await asyncio.wait_for(acquired.wait(), 3)
            assert await asyncio.wait_for(state_writer(), 3) == "55P03"
            # The FK lock remains held: grant's policy refresh must stay NO KEY UPDATE.
            assert (
                await grant_activation(
                    session, context=context, event_key="fk-compatible", persistent_write=False
                )
                is not None
            )
        release.set()
        await asyncio.wait_for(task, 3)
    finally:
        release.set()
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
