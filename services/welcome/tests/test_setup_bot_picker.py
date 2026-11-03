from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.methods import AnswerCallbackQuery
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from test_owner_dispatcher import TelegramSession, TestStorage

from gramly_welcome import owner_bot, setup_bot
from gramly_welcome.bot_ui import plain_markup
from gramly_welcome.models import ContentSetupRequest, ManagedBot, Owner
from gramly_welcome.owner_ui import OwnerUiMiddleware


@pytest.fixture
async def picker(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SimpleNamespace]:
    owner = Owner(id=1, telegram_id=11, first_name="Owner")
    bots = [ManagedBot(id=7, owner_id=1, telegram_id=77, username="synthetic_bot", display_name="Д" * 100,
                       is_active=True),
            ManagedBot(id=8, owner_id=1, telegram_id=78, username="second_bot", display_name="Второй",
                       is_active=True)]
    class Database:
        async def scalars(self, query: Any) -> list[Any]:
            rows = [b for b in bots if b.owner_id == owner.id and b.is_active]
            column = query.column_descriptions[0]
            if column['entity'] is ContentSetupRequest:
                return []
            assert query.compile().params['owner_id_1'] == owner.id
            if column['name'] == 'display_name':
                selected = query.compile().params['id_1']
                return [b.display_name for b in rows if b.id in selected]
            return rows

        async def scalar(self, query: Any) -> ManagedBot | None:
            params = query.compile().params
            assert params['owner_id_1'] == owner.id and 'is_active IS true' in str(query)
            return next((b for b in bots if b.id == params['id_1'] and b.owner_id == owner.id and b.is_active), None)

    @asynccontextmanager
    async def session() -> AsyncIterator[Database]:
        yield Database()
    monkeypatch.setattr(setup_bot, "session_factory", session)
    monkeypatch.setattr(owner_bot, "session_factory", session)
    monkeypatch.setattr(setup_bot, "enabled", lambda: None)
    monkeypatch.setattr(owner_bot, "owner_from_telegram", AsyncMock(return_value=owner))
    monkeypatch.setattr(owner_bot, "check_required_membership", AsyncMock(return_value=SimpleNamespace(allowed=True)))
    monkeypatch.setattr(owner_bot, "schedule_learning_notifications", AsyncMock())
    storage, telegram = TestStorage(), TelegramSession()
    client = Bot("100:TEST", session=telegram, default=DefaultBotProperties(parse_mode="HTML"))
    dispatcher = Dispatcher(storage=storage)
    for observer in (dispatcher.message, dispatcher.callback_query):
        observer.outer_middleware(OwnerUiMiddleware())
        observer.outer_middleware(owner_bot.OwnerMiddleware())
    router = Router()
    for source in (setup_bot.router, owner_bot.router):
        router.message.handlers.extend(source.message.handlers)
        router.callback_query.handlers.extend(source.callback_query.handlers)
    dispatcher.include_router(router)
    user = User(id=11, is_bot=False, first_name="Owner")
    serial = 0
    def ui() -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(storage.redis.values['welcome:owner-ui:100:11:11']))
    async def send(text: str) -> None:
        nonlocal serial
        serial += 1
        await dispatcher.feed_update(client, Update(update_id=serial, message=Message(
            message_id=1000+serial, date=datetime.now(UTC), chat=Chat(id=11, type="private"),
            from_user=user, text=text)))
    async def click(raw: str) -> None:
        nonlocal serial
        token = next(k for k, v in ui()['actions'].items() if v == raw)
        assert token.startswith('ui:')
        serial += 1
        await dispatcher.feed_update(client, Update(update_id=serial, callback_query=CallbackQuery(
            id=str(serial), chat_instance='synthetic-owner', from_user=user,
            message=telegram.messages[ui()['message_id']], data=token)))
    def screen() -> Message:
        return telegram.messages[ui()['message_id']]
    yield SimpleNamespace(owner=owner, bots=bots, send=send, click=click, screen=screen, telegram=telegram,
                          state=dispatcher.fsm.get_context(client, chat_id=11, user_id=11))
    await client.session.close()


async def test_setup_picker_signed_selection_survives_labels_and_reaches_review(picker: SimpleNamespace) -> None:
    await picker.send('/start setup_create')
    assert 'Выбрано: 0' in picker.screen().text
    first = picker.screen().reply_markup.inline_keyboard[0][0]
    assert len(first.text) == 64 and not first.text.startswith('Выбран')
    await picker.click('setup:username:0')
    assert await picker.state.get_state() is None
    assert isinstance(picker.telegram.calls[-1], AnswerCallbackQuery)
    assert picker.telegram.calls[-1].show_alert
    await picker.click('setup:pick:7')
    assert (await picker.state.get_data())['setup_bots'] == [7]
    assert 'Выбрано: 1' in picker.screen().text
    selected = picker.screen().reply_markup.inline_keyboard[0][0]
    assert selected.text.startswith('Выбран · ') and len(selected.text) == 64
    fallback = plain_markup(picker.screen().reply_markup)
    assert fallback is not None and fallback.inline_keyboard[0][0].text == selected.text
    await picker.click('setup:pick:8')
    assert (await picker.state.get_data())['setup_bots'] == [7, 8]
    assert 'Выбрано: 2' in picker.screen().text
    await picker.click('setup:pick:7')
    assert (await picker.state.get_data())['setup_bots'] == [8]
    assert not picker.screen().reply_markup.inline_keyboard[0][0].text.startswith('Выбран')
    await picker.click('setup:username:0')
    assert await picker.state.get_state() == setup_bot.SetupInput.username.state
    await picker.send('@synthetic_delegate')
    assert await picker.state.get_state() == setup_bot.SetupInput.note.state
    await picker.click('setup:note-empty:0')
    assert 'Проверьте заявку перед отправкой' in picker.screen().text
    assert 'Второй' in picker.screen().text
    assert 'synthetic_delegate' in picker.screen().text
    await picker.click('setup:out:0')
    assert await picker.state.get_state() is None and await picker.state.get_data() == {}
    assert 'Настройка приветок' in picker.screen().text and 'Заявок пока нет' in picker.screen().text


@pytest.mark.parametrize('unavailable', ['foreign', 'inactive', 'deleted'])
async def test_setup_picker_rejects_signed_bot_that_became_unavailable(
    picker: SimpleNamespace, unavailable: str,
) -> None:
    await picker.send('/start setup_create')
    if unavailable == 'foreign':
        picker.bots[0].owner_id = 2
    elif unavailable == 'inactive':
        picker.bots[0].is_active = False
    else:
        picker.bots.pop(0)
    await picker.click('setup:pick:7')
    assert (await picker.state.get_data()).get('setup_bots', []) == []
    error = picker.telegram.calls[-1]
    assert isinstance(error, AnswerCallbackQuery) and error.show_alert
    assert error.text is not None and 'Бот недоступен' in error.text
    await picker.click('setup:out:0')
    assert await picker.state.get_state() is None and await picker.state.get_data() == {}


async def test_setup_picker_without_bots_offers_connection(picker: SimpleNamespace) -> None:
    picker.bots.clear()
    await picker.send('/start setup_create')
    buttons = [b for row in picker.screen().reply_markup.inline_keyboard for b in row]
    assert 'Выбрано: 0' in picker.screen().text
    assert any('Подключить бота' in b.text for b in buttons)
    await picker.click('setup:addbot:0')
    assert await picker.state.get_state() == owner_bot.AddBotState.waiting_for_token.state
    assert (await picker.state.get_data())['setup_after_connect'] is True
