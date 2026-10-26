from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from telethon import types
from telethon.errors import InviteHashExpiredError, InviteRequestSentError

import gramly_welcome.view_bot as view_bot
import gramly_welcome.view_private as view_private


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", ["request_needed", "request_sent"])
async def test_approval_signals_never_collect_or_save_a_channel(monkeypatch: pytest.MonkeyPatch, signal: str) -> None:
    class Session:
        async def scalar(self, query: object) -> None:
            return None

    @asynccontextmanager
    async def sessions() -> AsyncIterator[Session]:
        yield Session()

    invite = types.ChatInvite(title="Private", color=0, photo=types.PhotoEmpty(id=1), participants_count=10,
                              channel=True, broadcast=True, request_needed=signal == "request_needed")
    client = AsyncMock(side_effect=[invite, InviteRequestSentError(request=None)])

    @asynccontextmanager
    async def lease(*args: object, **kwargs: object) -> AsyncIterator[tuple[int, AsyncMock]]:
        yield 1, client

    event = AsyncMock(return_value=False)
    collect = AsyncMock()
    monkeypatch.setattr(view_private, "session_factory", sessions)
    monkeypatch.setattr(view_private, "lease_account", lease)
    monkeypatch.setattr(view_private, "_link_event", event)
    monkeypatch.setattr(view_private, "collect_one", collect)
    with pytest.raises(view_private.JoinApprovalRequired) as error:
        await view_private.connect_private(7, "testInvite123")
    assert error.value.code == "join_approval_required"
    collect.assert_not_awaited()
    assert client.await_count == (1 if signal == "request_needed" else 2)
    assert event.await_args is not None
    assert event.await_args.args[1] == "private_link_join_approval_required"


@pytest.mark.asyncio
async def test_expired_invitation_is_not_approval() -> None:
    client = AsyncMock(side_effect=InviteHashExpiredError(request=None))
    with pytest.raises(InviteHashExpiredError):
        await view_private._import_channel(client, "testInvite123")


@pytest.mark.asyncio
async def test_mixed_batch_shows_instruction_and_keeps_normal_report(monkeypatch: pytest.MonkeyPatch) -> None:
    send = AsyncMock()
    detail = AsyncMock()
    monkeypatch.setattr(view_bot, "analytics_available", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "_admit_analysis", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "connect_private", AsyncMock(side_effect=view_private.JoinApprovalRequired()))
    monkeypatch.setattr(view_bot, "_public_channel_data", AsyncMock(return_value=(
        -10042, "publicchannel", "Public", 100, datetime.now(UTC))))
    monkeypatch.setattr(view_bot, "_collect_public_if_needed", AsyncMock())
    monkeypatch.setattr(view_bot, "_send_channel_detail", detail)
    monkeypatch.setattr(view_bot, "_send", send)
    assert await view_bot._analyze(42, 7, "t.me/+testInvite123 @publicchannel") == [-10042]
    detail.assert_awaited_once_with(42, 7, -10042)
    cards = [c for c in send.await_args_list if "отключите" in c.args[1]]
    assert len(cards) == 1
    buttons = [b for row in cards[0].kwargs["keyboard"].inline_keyboard for b in row]
    assert [b.text for b in buttons] == ["Как создать ссылку", "Отправить новую ссылку"]
    assert all(b.callback_data and not b.url for b in buttons)


@pytest.mark.asyncio
async def test_single_approval_never_sends_a_report(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(view_bot, "analytics_available", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "_admit_analysis", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "connect_private", AsyncMock(side_effect=view_private.JoinApprovalRequired()))
    detail, send = AsyncMock(), AsyncMock()
    monkeypatch.setattr(view_bot, "_send_channel_detail", detail)
    monkeypatch.setattr(view_bot, "_send", send)
    assert await view_bot._analyze(42, 7, "t.me/+testInvite123") == []
    detail.assert_not_awaited()
    assert send.await_args is not None
    assert "новую ссылку" in send.await_args.args[1]


@pytest.mark.skipif(not __import__("os").getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")
@pytest.mark.asyncio
async def test_replacement_receipts_are_deduplicated_and_measure_first_instruction(monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import uuid
    from datetime import timedelta

    from sqlalchemy import delete, select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import gramly_welcome.view_analysis as view_analysis
    from gramly_welcome.models import EventLog, Owner, ViewUserState

    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(view_private, "session_factory", sessions)
    owner_id = None
    token = view_analysis.observation.set(view_analysis.start(uuid.uuid4().int % 10000000000))
    try:
        async with sessions() as session:
            owner = Owner(telegram_id=-(uuid.uuid4().int % 1000000000000))
            session.add(owner)
            await session.commit()
            owner_id = owner.id
        await view_private._link_event(owner_id, "private_link_join_approval_required", "old-fingerprint")
        async with sessions() as session:
            state = await session.get(ViewUserState, owner_id)
            assert state is not None
            state.private_link_waiting_since = datetime.now(UTC) - timedelta(seconds=12)
            await session.commit()
        assert await view_private._link_event(owner_id, "private_link_received", "new-fingerprint")
        await view_private._link_event(owner_id, "private_link_replacement_received", "new-fingerprint")
        await view_private._link_event(owner_id, "private_link_analysis_started", "new-fingerprint")
        await view_private._link_event(owner_id, "private_link_analysis_started", "new-fingerprint")
        await view_private._link_event(owner_id, "private_link_analysis_completed", "new-fingerprint")
        async with sessions() as session:
            events = list((await session.scalars(select(EventLog).where(EventLog.owner_id == owner_id))).all())
            starts = [row for row in events if row.event_type == "private_link_analysis_started"]
            assert len(starts) == 1 and starts[0].context["replacement_wait_seconds"] >= 12
            completed = next(row for row in events if row.event_type == "private_link_analysis_completed")
            assert completed.context["replacement"] is True
            state = await session.get(ViewUserState, owner_id)
            assert state is not None and state.private_link_waiting_since is None
            assert all("invite_hash" not in row.context and "url" not in row.context for row in events)
    finally:
        view_analysis.observation.reset(token)
        if owner_id:
            async with sessions() as session:
                await session.execute(delete(Owner).where(Owner.id == owner_id))
                await session.commit()
        await engine.dispose()
