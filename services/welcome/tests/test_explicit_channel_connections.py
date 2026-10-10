from __future__ import annotations

import os
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome.channel_connections import connect_channels, connection_rights, disconnect_channel
from gramly_welcome.models import Base, Channel, ManagedBot, Owner
from gramly_welcome.processor import _process_bot_membership, _upsert_channel


@pytest.mark.parametrize("kind,status,invite,expected", [
    ("channel", "administrator", True, True),
    ("channel", "administrator", False, False),
    ("channel", "member", True, False),
    ("supergroup", "administrator", True, False),
])
def test_connection_requires_selected_channel_and_bot_rights(
    kind: str, status: str, invite: bool, expected: bool,
) -> None:
    assert connection_rights({"type": kind}, {"status": status, "can_invite_users": invite}) is expected


@pytest.mark.asyncio
async def test_unsolicited_membership_does_not_create_channel() -> None:
    session = AsyncMock()
    session.scalar.return_value = None
    bot = ManagedBot(id=1, owner_id=1)
    assert await _process_bot_membership(session, bot, {
        "chat": {"id": -1001, "type": "channel", "title": "Not selected"},
        "new_chat_member": {"status": "administrator", "can_invite_users": True},
    })
    session.execute.assert_not_awaited()
    assert await _upsert_channel(session, 1, {"id": -1001, "title": "Not selected"}) is None
    session.add.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")
async def test_connections_scope_revoke_and_membership_reactivation() -> None:
    schema = "explicit_" + uuid.uuid4().hex
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"])
    async with engine.begin() as conn:
        await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    scoped = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"],
                                connect_args={"server_settings": {"search_path": schema}})
    try:
        async with scoped.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(scoped, expire_on_commit=False)() as session:
            owner = Owner(telegram_id=1)
            other = Owner(telegram_id=2)
            session.add_all([owner, other])
            await session.flush()
            bot = ManagedBot(owner_id=owner.id, public_id=uuid.uuid4(), telegram_id=10, username="test", display_name="Test",
                             token_ciphertext="test", webhook_secret="test", path_secret="test")
            session.add(bot)
            await session.flush()
            chats: list[dict[str, Any]] = [{"id": -1001, "type": "channel", "title": "Same"},
                                          {"id": -1002, "type": "channel", "title": "Same"}]
            with pytest.raises(LookupError):
                await connect_channels(session, owner_id=other.id, bot_id=bot.id, chats=chats)
            await connect_channels(session, owner_id=owner.id, bot_id=bot.id, chats=chats)
            await session.flush()
            channels = list((await session.scalars(select(Channel).order_by(Channel.telegram_id))).all())
            assert len(channels) == 2 and all(c.connection_enabled and c.is_active for c in channels)
            channel = channels[0]
            await disconnect_channel(session, owner_id=owner.id, channel_id=channel.id)
            await session.flush()
            assert await _upsert_channel(session, bot.id, {"id": channel.telegram_id}) is None
            await _process_bot_membership(session, bot, {
                "chat": {"id": channel.telegram_id, "type": "channel"},
                "new_chat_member": {"status": "administrator", "can_invite_users": True},
            })
            await session.refresh(channel)
            assert not channel.connection_enabled and not channel.is_active
            assert channels[1].is_active
            with pytest.raises(LookupError):
                await disconnect_channel(session, owner_id=other.id, channel_id=channels[1].id)
            await session.rollback()
    finally:
        await scoped.dispose()
        async with engine.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        await engine.dispose()


@pytest.mark.asyncio
async def test_old_confirmation_and_cancelled_state_never_call_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import owner_bot
    state = AsyncMock()
    state.get_state.return_value = owner_bot.ChannelConnectionState.selecting.state
    state.get_data.return_value = {"connection_nonce": "new"}
    callback = AsyncMock()
    callback.data = "connect-confirm:old"
    provider = AsyncMock()
    monkeypatch.setattr(owner_bot, "_get_owned", provider)
    await owner_bot.connection_confirm(callback, Owner(id=1), state)
    provider.assert_not_awaited()
    callback.answer.assert_awaited_once()
    state.get_state.return_value = None
    callback.data = "connect-confirm:new"
    await owner_bot.connection_confirm(callback, Owner(id=1), state)
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_chat_selection_preserves_distinct_ids_and_invalidates_old_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from gramly_welcome import owner_bot
    data: dict[str, Any] = {"connection_nonce": "old", "connection_bot_id": 7,
                            "connection_request_id": 123,
                            "connection_expires_at": (datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
                            "connection_chats": [{"id": -1, "title": "Same"}]}
    state = AsyncMock()
    state.get_data.return_value = data
    message = SimpleNamespace(chat_shared=SimpleNamespace(request_id=123, chat_id=-2, title="Same", username=None))
    monkeypatch.setattr(owner_bot, "_get_owned", AsyncMock(return_value=ManagedBot(id=7, username="test")))
    render = AsyncMock()
    monkeypatch.setattr(owner_bot, "owner_answer", render)
    await owner_bot.connection_selected(message, Owner(id=1), state)
    staged = state.update_data.call_args.kwargs
    assert [chat["id"] for chat in staged["connection_chats"]] == [-1, -2]
    assert staged["connection_nonce"] != "old"
    assert "Same (-1)" in render.call_args.args[1] and "Same (-2)" in render.call_args.args[1]


@pytest.mark.asyncio
async def test_native_picker_is_durable_and_sends_nothing_before_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    from aiogram.types import KeyboardButton, KeyboardButtonRequestChat, ReplyKeyboardMarkup

    from gramly_welcome import owner_ui
    captured: list[dict[str, Any]] = []
    def stage(payload: dict[str, Any]) -> bool:
        captured.append(payload)
        return True
    monkeypatch.setattr(owner_ui, "stage_screen", stage)
    message = AsyncMock()
    message.chat.id = 1
    markup = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Select", request_chat=KeyboardButtonRequestChat(
        request_id=42, chat_is_channel=True,
    ))]])
    await owner_ui.answer_with_reply_keyboard(message, "Select exact channel", markup)
    message.answer.assert_not_awaited()
    assert captured[0]["notification"] and captured[0]["anchor"] is None
    assert ReplyKeyboardMarkup.model_validate(captured[0]["markup"]).keyboard[0][0].request_chat == markup.keyboard[0][0].request_chat


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")
async def test_migration_preserves_legacy_state_and_fences_old_writers() -> None:
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.exc import IntegrityError
    schema = "explicit_migration_" + uuid.uuid4().hex
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"])
    path = Path(__file__).parents[1] / "alembic/versions/0057_explicit_channel_connections.py"
    spec = importlib.util.spec_from_file_location("explicit_migration", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    def upgrade(conn: Any) -> None:
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            await conn.exec_driver_sql(f'SET LOCAL search_path="{schema}"')
            await conn.exec_driver_sql('CREATE TABLE channel(id bigint PRIMARY KEY,is_active boolean NOT NULL)')
            await conn.exec_driver_sql('INSERT INTO channel VALUES (1,true),(2,false)')
            await conn.run_sync(upgrade)
            rows = (await conn.exec_driver_sql('SELECT is_active,connection_enabled FROM channel ORDER BY id')).all()
            assert [tuple(row) for row in rows] == [(True, True), (False, False)]
            await conn.exec_driver_sql('INSERT INTO channel(id) VALUES (3)')
            row = (await conn.exec_driver_sql('SELECT is_active,connection_enabled FROM channel WHERE id=3')).one()
            assert row == (False, False)
            with pytest.raises(IntegrityError):
                async with conn.begin_nested():
                    await conn.exec_driver_sql('INSERT INTO channel(id,is_active) VALUES (4,true)')
    finally:
        async with engine.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await engine.dispose()
