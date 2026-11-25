from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import GetMe
from sqlalchemy.exc import IntegrityError

from gramly_welcome import owner_bot, setup_bot
from gramly_welcome.channel_approval import ApprovalConflict
from gramly_welcome.commercial import BotLimitError


def context() -> FSMContext:
    return FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=2))


@pytest.mark.parametrize("entry", ["start", "callback"])
@pytest.mark.parametrize("existing", [False, True])
async def test_add_bot_entries_reset_only_fsm(
    monkeypatch: pytest.MonkeyPatch, entry: str, existing: bool,
) -> None:
    state = context()
    await state.set_state(owner_bot.ReconnectBotState.waiting_for_token)
    await state.update_data(destination_bot_id=99, setup_after_connect=True, catalog_template_id=3)
    owner = SimpleNamespace(id=1, bots=[{"id": 10, "channels": [20], "captcha": False}] if existing else [])
    before = deepcopy(owner.bots)
    message = SimpleNamespace(text="/start add_bot")
    answer, menu = AsyncMock(), AsyncMock()
    monkeypatch.setattr(owner_bot, "owner_answer", answer)
    monkeypatch.setattr(owner_bot, "show_main_menu", menu)
    monkeypatch.setattr(owner_bot, "session_factory", Mock(side_effect=AssertionError("Entry must not change bots")))
    if entry == "start":
        await owner_bot.start(message, owner, state)
    else:
        callback = SimpleNamespace(message=message, answer=AsyncMock())
        await owner_bot.add_bot(callback, state)
        callback.answer.assert_awaited_once()
    assert await state.get_state() == owner_bot.AddBotState.waiting_for_token.state
    assert await state.get_data() == {}
    assert owner.bots == before
    menu.assert_not_awaited()
    answer.assert_awaited_once()
    assert answer.await_args is not None
    assert "шаг 1 из 3" in answer.await_args.args[1]
    assert answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url == "https://t.me/BotFather?start=bot"


async def test_plain_start_leaves_token_input_and_connect_link_keeps_owner_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    state = context()
    await state.set_state(owner_bot.AddBotState.waiting_for_token)
    await state.update_data(catalog_template_id=3)
    menu, connect = AsyncMock(), AsyncMock()
    monkeypatch.setattr(owner_bot, "show_main_menu", menu)
    monkeypatch.setattr(owner_bot, "start_channel_selection", connect)
    owner = SimpleNamespace(id=1)
    message = SimpleNamespace(text="/start", chat=SimpleNamespace(type="private"))
    await owner_bot.start(message, owner, state)
    assert await state.get_state() is None and await state.get_data() == {}
    menu.assert_awaited_once_with(message, owner, start_intro=True)
    message = SimpleNamespace(text="/start connect_10")
    await owner_bot.start(message, owner, state)
    connect.assert_awaited_once_with(message, owner, state, 10)


async def test_catalog_entry_still_preserves_selected_template(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def session() -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(id=3, is_active=True, title="Пример")))
    monkeypatch.setattr(owner_bot, "session_factory", session)
    monkeypatch.setattr(owner_bot, "owner_answer", AsyncMock())
    state = context()
    await state.update_data(stale=True)
    await owner_bot.start(SimpleNamespace(text="/start catalog_3"), SimpleNamespace(id=1), state)
    assert await state.get_state() == owner_bot.AddBotState.waiting_for_token.state
    assert await state.get_data() == {"catalog_template_id": 3}


async def test_setup_addbot_caller_keeps_return_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_bot, "enabled", lambda: None)
    monkeypatch.setattr(owner_bot, "owner_answer", AsyncMock())
    callback = SimpleNamespace(data="setup:addbot:0", message=SimpleNamespace(), answer=AsyncMock())
    state = context()
    await setup_bot.setup_action(callback, SimpleNamespace(id=1), state)
    assert await state.get_state() == owner_bot.AddBotState.waiting_for_token.state
    assert await state.get_data() == {"setup_after_connect": True}


@pytest.fixture
async def token_flow(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = context()
    await state.set_state(owner_bot.AddBotState.waiting_for_token)
    provider = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(
        id=100, is_bot=True, first_name="Synthetic", username="synthetic_bot")))
    @asynccontextmanager
    async def bot(token: str) -> AsyncIterator[SimpleNamespace]:
        yield provider
    @asynccontextmanager
    async def session() -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace()
    managed = SimpleNamespace(id=10, username="synthetic_bot")
    mocks = {
        "owner_answer": AsyncMock(), "create_managed_bot": AsyncMock(return_value=managed),
        "configure_customer_webhook": AsyncMock(), "set_webhook_configured": AsyncMock(),
        "ensure_free_access": AsyncMock(), "list_owned_bots": AsyncMock(return_value=([managed], 1)),
        "delete_bot": AsyncMock(), "remove_customer_webhook": AsyncMock(),
    }
    for name, fake in mocks.items():
        monkeypatch.setattr(owner_bot, name, fake)
    monkeypatch.setattr(owner_bot, "Bot", bot)
    monkeypatch.setattr(owner_bot, "session_factory", session)
    settings = SimpleNamespace()
    monkeypatch.setattr(owner_bot, "get_settings", lambda: settings)
    message = SimpleNamespace(text="123456:synthetic-only-token", delete=AsyncMock())
    return SimpleNamespace(state=state, provider=provider, message=message, owner=SimpleNamespace(id=1),
                           managed=managed, settings=settings, **mocks)


async def test_invalid_token_remains_retryable_without_provider_call(token_flow: SimpleNamespace) -> None:
    flow = token_flow
    flow.message.text = "not-a-token"
    await owner_bot.receive_token(flow.message, flow.owner, flow.state)
    flow.message.delete.assert_awaited_once()
    flow.provider.get_me.assert_not_awaited()
    flow.create_managed_bot.assert_not_awaited()
    assert await flow.state.get_state() == owner_bot.AddBotState.waiting_for_token.state
    assert "некорректно" in flow.owner_answer.await_args.args[1]


@pytest.mark.parametrize("failure", ["unauthorized", "own_duplicate", "foreign_duplicate", "limit", "webhook"])
async def test_token_failures_keep_retry_and_preserve_existing_bots(
    token_flow: SimpleNamespace, failure: str,
) -> None:
    flow = token_flow
    unauthorized = TelegramUnauthorizedError(method=GetMe(), message="Synthetic invalid token")
    if failure == "unauthorized":
        flow.provider.get_me.side_effect = unauthorized
    elif failure in {"own_duplicate", "foreign_duplicate"}:
        flow.create_managed_bot.side_effect = IntegrityError(None, None, Exception("Synthetic unique conflict"))
    elif failure == "limit":
        flow.create_managed_bot.side_effect = BotLimitError("Synthetic limit")
    else:
        flow.configure_customer_webhook.side_effect = unauthorized
    await owner_bot.receive_token(flow.message, flow.owner, flow.state)
    flow.message.delete.assert_awaited_once()
    assert await flow.state.get_state() == owner_bot.AddBotState.waiting_for_token.state
    flow.set_webhook_configured.assert_not_awaited()
    flow.ensure_free_access.assert_not_awaited()
    if failure == "webhook":
        flow.delete_bot.assert_awaited_once()
        assert flow.delete_bot.await_args.args[1] == flow.managed.id
    else:
        flow.delete_bot.assert_not_awaited()
    flow.remove_customer_webhook.assert_not_awaited()
    assert "⚠️" in flow.owner_answer.await_args.args[1]


async def test_valid_token_reaches_channel_step_and_can_retry_after_failure(token_flow: SimpleNamespace) -> None:
    flow = token_flow
    flow.provider.get_me.side_effect = TelegramUnauthorizedError(method=GetMe(), message="Synthetic invalid token")
    await owner_bot.receive_token(flow.message, flow.owner, flow.state)
    flow.provider.get_me.side_effect = None
    await owner_bot.receive_token(flow.message, flow.owner, flow.state)
    flow.configure_customer_webhook.assert_awaited_once_with(flow.managed, flow.message.text, flow.settings)
    identity = flow.create_managed_bot.await_args.args[3]
    assert (identity.id, identity.is_bot, identity.username, identity.full_name) == (100, True, "synthetic_bot", "Synthetic")
    flow.set_webhook_configured.assert_awaited_once()
    assert flow.set_webhook_configured.await_args.args[1:] == (flow.managed.id, True)
    flow.delete_bot.assert_not_awaited()
    assert await flow.state.get_state() is None
    assert "шаг 2 из 3" in flow.owner_answer.await_args.args[1]
    keyboard = flow.owner_answer.await_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[0][0].url == "https://t.me/synthetic_bot?startchannel&admin=invite_users+manage_chat"


async def test_pending_approval_conflict_refreshes_actionable_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def session() -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace()
    channel = SimpleNamespace(id=7, bot_id=3, approval_delay_seconds=0, auto_approve=False)
    redraw = AsyncMock()
    monkeypatch.setattr(owner_bot, "session_factory", session)
    monkeypatch.setattr(owner_bot, "owned_channel", AsyncMock(return_value=channel))
    monkeypatch.setattr(owner_bot, "channel_request_counts", AsyncMock(return_value={7: (1, 0)}))
    monkeypatch.setattr(owner_bot, "set_channel_approval", AsyncMock(
        side_effect=ApprovalConflict("Previous changes are still applying"),
    ))
    monkeypatch.setattr(owner_bot, "send_channel_approval_screen", redraw)
    callback = SimpleNamespace(data="channel-approval-set:7:1:1:new", message=object(), answer=AsyncMock())
    owner = SimpleNamespace(id=1)
    await owner_bot.channel_approval_set(callback, owner)
    callback.answer.assert_awaited_once_with("Previous changes are still applying", show_alert=True)
    redraw.assert_awaited_once_with(callback.message, owner, 7)
