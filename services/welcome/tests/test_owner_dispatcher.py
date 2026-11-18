from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import (
    AnswerCallbackQuery,
    AnswerPreCheckoutQuery,
    DeleteMessage,
    EditMessageText,
    SendMessage,
    SendVideo,
)
from aiogram.methods.base import TelegramMethod
from aiogram.types import (
    CallbackQuery,
    Chat,
    FSInputFile,
    InlineKeyboardMarkup,
    Message,
    PreCheckoutQuery,
    SuccessfulPayment,
    Update,
    User,
    Video,
)
from redis.asyncio import Redis
from redis.exceptions import RedisError

from gramly_welcome import owner_bot, owner_ui
from gramly_welcome.bot_ui import BotUiTheme
from gramly_welcome.content_compiler import CompiledOperation
from gramly_welcome.content_service import ContentSetupLocked
from gramly_welcome.models import ContentFlow, ContentFlowVersion, ContentStep, ManagedBot, Owner
from gramly_welcome.owner_ui import OwnerUiMiddleware


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [False, True])
async def test_start_video_upload_fallback(stale: bool) -> None:
    cache = AsyncMock()
    bot = SimpleNamespace(id=123, send_video=AsyncMock())
    result = SimpleNamespace(message_id=45, video=SimpleNamespace(file_id="refreshed"))
    if stale:
        cache.get.return_value = b"expired"
        bot.send_video.side_effect = [
            TelegramBadRequest(method=SendVideo(chat_id=11, video="expired"), message="wrong file identifier"),
            result,
        ]
    else:
        cache.get.side_effect = cache.set.side_effect = RedisError("unavailable")
        bot.send_video.return_value = result
    assert await owner_ui.send_start_intro(
        cast(Bot, bot), 11, InlineKeyboardMarkup(inline_keyboard=[]), cache=cast(Redis, cache),
    ) == 45
    assert bot.send_video.await_count == (2 if stale else 1)
    assert isinstance(bot.send_video.await_args.args[1], FSInputFile)
    if stale:
        assert bot.send_video.await_args_list[0].args[1] == "expired"
    cache.set.assert_awaited_once_with(
        f"welcome:owner-start-video:123:{owner_ui.START_INTRO_PATH.name}", "refreshed", ex=90 * 86400,
    )


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str, **_kwargs: Any) -> None:
        self.values[key] = value


class TestStorage(MemoryStorage):
    __test__ = False

    def __init__(self) -> None:
        super().__init__()
        self.redis = FakeRedis()


class TelegramSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod[Any]] = []
        self.messages: dict[int, Message] = {}
        self.next_id = 40

    async def close(self) -> None:
        pass

    async def make_request(self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None) -> Any:
        self.calls.append(method)
        if isinstance(method, SendVideo):
            if isinstance(method.video, FSInputFile):
                data = b"".join([chunk async for chunk in method.video.read(bot)])
                assert data == owner_ui.START_INTRO_PATH.read_bytes()
                assert data[4:8] == b"ftyp"
            else:
                assert method.video == "intro"
            self.next_id += 1
            message = Message(
                message_id=self.next_id,
                date=datetime.now(UTC),
                chat=Chat(id=11, type="private"),
                from_user=User(id=bot.id, is_bot=True, first_name="Gramly"),
                video=Video(file_id="intro", file_unique_id="intro", width=720, height=960, duration=16),
                caption=method.caption,
                reply_markup=method.reply_markup if isinstance(method.reply_markup, InlineKeyboardMarkup) else None,
            ).as_(bot)
            self.messages[message.message_id] = message
            return message
        if isinstance(method, (SendMessage, EditMessageText)):
            if isinstance(method, SendMessage):
                self.next_id += 1
                message_id = self.next_id
            else:
                message_id = int(method.message_id or 0)
            message = Message(
                message_id=message_id,
                date=datetime.now(UTC),
                chat=Chat(id=11, type="private"),
                from_user=User(id=bot.id, is_bot=True, first_name="Gramly"),
                text=method.text,
                reply_markup=method.reply_markup
                if isinstance(method.reply_markup, InlineKeyboardMarkup)
                else None,
            ).as_(bot)
            self.messages[message_id] = message
            return message
        if isinstance(method, (AnswerCallbackQuery, AnswerPreCheckoutQuery, DeleteMessage)):
            if isinstance(method, DeleteMessage):
                self.messages.pop(method.message_id, None)
            return True
        raise AssertionError(f"Unexpected Telegram method: {type(method).__name__}")

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        raise AssertionError("No download in dispatcher smoke")
        yield b""  # pragma: no cover


@pytest.mark.asyncio
async def test_bot_card_reads_only_contacts_and_channels(monkeypatch: pytest.MonkeyPatch) -> None:
    queries: list[Any] = []

    class Database:
        async def __aenter__(self) -> Database:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def execute(self, query: Any) -> Any:
            queries.append(query)
            return SimpleNamespace(one=lambda: (9, 6, 2, 1))

        async def scalars(self, query: Any) -> Any:
            queries.append(query)
            return SimpleNamespace(all=lambda: [])

    monkeypatch.setattr(owner_bot, "session_factory", Database)
    history = AsyncMock(side_effect=AssertionError("Bot cards must not aggregate delivery history"))
    monkeypatch.setattr(owner_bot, "bot_statistics", history)
    render = AsyncMock()
    monkeypatch.setattr(owner_bot, "owner_answer", render)
    managed = ManagedBot(id=7, owner_id=1, telegram_id=77, username="test_bot", display_name="Test")
    message = Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=11, type="private"))

    await owner_bot.send_bot_card(message, managed)

    assert [[table.name for table in query.get_final_froms()] for query in queries] == [
        ["contact"], ["channel"],
    ]
    assert all(query.compile().params["bot_id_1"] == managed.id for query in queries)
    history.assert_not_awaited()
    assert render.await_args is not None
    assert "Живые: <b>6</b>" in render.await_args.args[1]
    assert "Мёртвые: <b>2</b>" in render.await_args.args[1]


@pytest.mark.asyncio
async def test_real_owner_dispatcher_routes_encoded_callbacks_and_preserves_fsm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = Owner(id=1, telegram_id=11, first_name="Owner")
    managed = ManagedBot(id=7, owner_id=1, telegram_id=77, username="test_bot", display_name="Test")
    flow = ContentFlow(id=8, bot_id=7, kind="welcome", assignment_mode="all")
    version = ContentFlowVersion(id=9, flow_id=8, version=1, first_delay_seconds=0, edit_revision=1)
    step = ContentStep(
        id=10, version_id=9, position=0, payload={"type": "text", "text": "Preview"}, delay_after_seconds=10
    )
    final_step = ContentStep(
        id=12, version_id=9, position=1, payload={"type": "text", "text": "Final"}, delay_after_seconds=0
    )
    snapshot = SimpleNamespace(flow=flow, version=version, steps=[step, final_step])

    class Database:
        async def __aenter__(self) -> Database:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def get(self, *args: Any) -> Any:
            return owner if args[0] is Owner else managed

        async def scalars(self, *args: Any) -> Any:
            return SimpleNamespace(all=lambda: [])

        async def scalar(self, *args: Any) -> Any:
            return SimpleNamespace(original_amount=100, owner_id=1)

        async def commit(self) -> None:
            pass

    monkeypatch.setattr(owner_bot, "session_factory", Database)
    load_owner = AsyncMock(return_value=owner)
    monkeypatch.setattr(owner_bot, "owner_from_telegram", load_owner)
    monkeypatch.setattr(
        owner_bot, "check_required_membership", AsyncMock(return_value=SimpleNamespace(allowed=True))
    )
    monkeypatch.setattr(owner_bot, "schedule_learning_notifications", AsyncMock())
    monkeypatch.setattr(owner_bot, "load_bot_ui_theme", AsyncMock(return_value=BotUiTheme()))
    monkeypatch.setattr(owner_bot, "list_owned_bots", AsyncMock(return_value=([managed], 1)))
    monkeypatch.setattr(owner_bot, "_get_owned", AsyncMock(return_value=managed))
    monkeypatch.setattr(owner_bot, "bot_contact_statistics", AsyncMock(return_value={"live": 1, "dead": 0}))
    monkeypatch.setattr(owner_bot, "bot_channels", AsyncMock(return_value=[]))
    ensure_flow = AsyncMock(return_value=flow)
    open_draft = AsyncMock(return_value=version)
    monkeypatch.setattr(owner_bot, "ensure_default_welcome_flow", ensure_flow)
    monkeypatch.setattr(owner_bot, "open_draft", open_draft)
    monkeypatch.setattr(owner_bot, "draft_snapshot", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(owner_bot, "check_draft_revision", AsyncMock(return_value=version))
    monkeypatch.setattr(owner_bot, "owner_flow_step_limit", AsyncMock(return_value=5))
    monkeypatch.setattr(owner_bot, "owner_flow_attachment_limit", AsyncMock(return_value=5))
    monkeypatch.setattr(owner_bot, "_flow_usage", AsyncMock(return_value=(2, 0)))
    monkeypatch.setattr(
        owner_bot,
        "compile_preview_operations",
        AsyncMock(return_value=[CompiledOperation("text", step.payload, [])]),
    )
    monkeypatch.setattr(owner_bot, "ObjectStorage", lambda settings: object())
    mutation = AsyncMock()
    monkeypatch.setattr(owner_bot, "set_step_delay", mutation)
    settlement = AsyncMock()
    monkeypatch.setattr(owner_bot, "settle_stars_payment", settlement)
    async def captcha_setting(_session: Any, *, owner_id: int, bot_id: int, enabled: bool) -> ManagedBot:
        assert owner_id == owner.id and bot_id == managed.id
        managed.audience_captcha_enabled = enabled
        return managed
    captcha_mutation = AsyncMock(side_effect=captcha_setting)
    monkeypatch.setattr(owner_bot, "set_audience_captcha", captcha_mutation)

    storage, telegram = TestStorage(), TelegramSession()
    client = Bot("100:TEST", session=telegram, default=DefaultBotProperties(parse_mode="HTML"))
    dispatcher = Dispatcher(storage=storage)
    router = Router()
    # Copy the production registrations, including StateFilter and F.data
    # predicates, without attaching/reparenting the module-global router.
    router.message.handlers.extend(owner_bot.router.message.handlers)
    router.callback_query.handlers.extend(owner_bot.router.callback_query.handlers)
    router.pre_checkout_query.handlers.extend(owner_bot.router.pre_checkout_query.handlers)
    for observer in (dispatcher.message, dispatcher.callback_query):
        observer.outer_middleware(OwnerUiMiddleware())
        observer.outer_middleware(owner_bot.OwnerMiddleware())
    dispatcher.pre_checkout_query.outer_middleware(owner_bot.OwnerMiddleware())
    dispatcher.include_router(router)
    user = User(id=11, is_bot=False, first_name="Owner")
    update_id = 0

    def state() -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(storage.redis.values["welcome:owner-ui:100:11:11"]))

    async def send_text(text: str) -> None:
        nonlocal update_id
        update_id += 1
        await dispatcher.feed_update(
            client,
            Update(
                update_id=update_id,
                message=Message(
                    message_id=1000 + update_id,
                    date=datetime.now(UTC),
                    chat=Chat(id=11, type="private"),
                    from_user=user,
                    text=text,
                ),
            ),
        )

    async def click(raw: str) -> str:
        nonlocal update_id
        encoded = str(next(token for token, action in state()["actions"].items() if action == raw))
        assert encoded.startswith("ui:")
        update_id += 1
        await dispatcher.feed_update(
            client,
            Update(
                update_id=update_id,
                callback_query=CallbackQuery(
                    id=str(update_id),
                    chat_instance="owner-chat",
                    from_user=user,
                    message=telegram.messages[state()["message_id"]],
                    data=encoded,
                ),
            ),
        )
        return encoded

    await send_text("/privacy")
    assert storage.redis.values == {}
    load_owner.assert_not_awaited()
    policy_url = "https://gramly.tech/privacy/"

    def has_link(message: Message, url: str) -> bool:
        markup = message.reply_markup
        return markup is not None and any(
            button.url == url for row in markup.inline_keyboard for button in row
        )

    terms_url = "https://gramly.tech/terms/"
    assert has_link(telegram.messages[telegram.next_id], policy_url)
    await send_text("/terms")
    assert has_link(telegram.messages[telegram.next_id], terms_url)
    assert storage.redis.values == {}
    load_owner.assert_not_awaited()
    asset = Path(__file__).resolve().parents[2] / "crm/static/learning/00-hello-intro-v1.mp4"
    monkeypatch.setattr(owner_ui, "START_INTRO_PATH", asset)
    before_start = len(telegram.calls)
    await send_text("/start")
    anchor = state()["message_id"]
    assert state()["video_menu"] is True and not state()["preview_ids"]
    assert has_link(telegram.messages[anchor], policy_url)
    assert has_link(telegram.messages[anchor], terms_url)
    assert not has_link(telegram.messages[anchor], owner_ui.START_INTRO_URL)
    intro = [call for call in telegram.calls if isinstance(call, SendVideo)]
    assert len(intro) == 1 and isinstance(intro[0].video, FSInputFile)
    assert intro[0].video.filename == asset.name
    assert intro[0].caption is None and intro[0].reply_markup is not None
    assert not any(isinstance(call, SendMessage) for call in telegram.calls[before_start:])
    intro_id = anchor
    await click("menu:bots")
    anchor = state()["message_id"]
    assert anchor != intro_id and state()["video_menu"] is False
    assert intro_id not in telegram.messages
    # Aiogram injects `owner`, not `_owner`: this command must not retry forever.
    await send_text("/help")
    assert "Видеообучение и поддержка" in (telegram.messages[anchor].text or "")
    assert has_link(telegram.messages[anchor], policy_url)
    assert has_link(telegram.messages[anchor], terms_url)
    await click("menu:home")
    assert not has_link(telegram.messages[anchor], owner_ui.START_INTRO_URL)
    assert any(isinstance(call, DeleteMessage) and call.message_id == intro_id for call in telegram.calls)
    assert len([call for call in telegram.calls if isinstance(call, SendVideo)]) == 1
    await click("menu:bots")
    await click("bot:7")
    await click("bot-more:7")
    assert "Капча для новых подписчиков: <b>выключена</b>" in (telegram.messages[anchor].text or "")
    await click("bot-captcha:7:1")
    assert "Капча для новых подписчиков: <b>включена</b>" in (telegram.messages[anchor].text or "")
    await click("bot-captcha:7:0")
    assert "сразу добавляет" in (telegram.messages[anchor].text or "")
    assert captcha_mutation.await_count == 2
    await click("bot:7")
    await click("msg:7")
    await click("chain:step:9:10")
    assert state()["preview_ids"]
    await click("chain:delay-input:9:10")
    fsm = dispatcher.fsm.get_context(client, chat_id=11, user_id=11)
    assert await fsm.get_state() == owner_bot.ChainDelayState.waiting_for_delay.state
    assert await fsm.get_data() == {"version_id": 9, "step_id": 10, "expected_revision": 1}
    assert state()["preview_ids"] == []
    before_document = state()
    for command, url in [("/privacy", policy_url), ("/terms", terms_url)]:
        await send_text(command)
        assert state() == before_document
        assert await fsm.get_state() == owner_bot.ChainDelayState.waiting_for_delay.state
        assert has_link(telegram.messages[telegram.next_id], url)
    await send_text("not a delay")
    assert await fsm.get_state() == owner_bot.ChainDelayState.waiting_for_delay.state
    assert not mutation.called
    await click("chain:editor:9")
    assert await fsm.get_state() is None
    await click("chain:step:9:10")
    await click("chain:delay-input:9:10")
    await send_text("01:30")
    assert mutation.await_args is not None
    assert mutation.await_args.args[1:] == (1, 10, 90)
    assert await fsm.get_state() is None
    assert state()["message_id"] == anchor

    # Settlement queues the single receipt; the handler neither sends a second
    # confirmation nor erases an in-progress owner form.
    await click("chain:step:9:10")
    await click("chain:delay-input:9:10")
    prior_state = await fsm.get_data()
    update_id += 1
    await dispatcher.feed_update(
        client,
        Update(
            update_id=update_id,
            pre_checkout_query=PreCheckoutQuery(
                id="pre-checkout",
                from_user=user,
                currency="XTR",
                total_amount=100,
                invoice_payload="11111111-1111-1111-1111-111111111111",
            ),
        ),
    )
    assert any(isinstance(call, AnswerPreCheckoutQuery) and call.ok for call in telegram.calls)
    assert await fsm.get_state() == owner_bot.ChainDelayState.waiting_for_delay.state
    # A confirmed payment must be settled even if channel membership changed
    # after checkout. Membership still guards ordinary owner navigation.
    membership = AsyncMock(return_value=SimpleNamespace(allowed=False))
    monkeypatch.setattr(owner_bot, "check_required_membership", membership)
    update_id += 1
    await dispatcher.feed_update(
        client,
        Update(
            update_id=update_id,
            message=Message(
                message_id=3000,
                date=datetime.now(UTC),
                chat=Chat(id=11, type="private"),
                from_user=user,
                successful_payment=SuccessfulPayment(
                    currency="XTR",
                    total_amount=100,
                    invoice_payload="invoice",
                    telegram_payment_charge_id="charge",
                    provider_payment_charge_id="provider",
                ),
            ),
        ),
    )
    assert state()["message_id"] == anchor
    assert await fsm.get_data() == prior_state
    assert not membership.called
    assert settlement.await_count == 1
    assert not any(
        isinstance(call, SendMessage) and "Business активирован" in call.text for call in telegram.calls
    )
    assert all(call.message_id == anchor for call in telegram.calls if isinstance(call, EditMessageText))
    monkeypatch.setattr(
        owner_bot, "check_required_membership", AsyncMock(return_value=SimpleNamespace(allowed=True))
    )
    await send_text("📈 Аналитика")
    assert await fsm.get_state() is None
    assert "Аналитика GramlyHello" in (telegram.messages[anchor].text or "")
    assert state()["route"] == "menu:analytics"

    # The same trusted notification is routed normally with no active form.
    update_id += 1
    await dispatcher.feed_update(
        client,
        Update(
            update_id=update_id,
            message=Message(
                message_id=3001,
                date=datetime.now(UTC),
                chat=Chat(id=11, type="private"),
                from_user=user,
                successful_payment=SuccessfulPayment(
                    currency="XTR",
                    total_amount=100,
                    invoice_payload="second-invoice",
                    telegram_payment_charge_id="second-charge",
                    provider_payment_charge_id="provider",
                ),
            ),
        ),
    )
    assert state()["message_id"] == anchor
    assert settlement.await_count == 2
    assert not any(isinstance(call, SendMessage) and "Business активирован" in call.text for call in telegram.calls)
    await send_text("неизвестный текст")
    assert "Выберите действие" in (telegram.messages[anchor].text or "")
    assert state()["message_id"] == anchor
    await send_text("/start")
    new_anchor = state()["message_id"]
    assert new_anchor != anchor
    assert anchor not in telegram.messages
    assert telegram.messages[new_anchor].video is not None and telegram.messages[new_anchor].caption is None
    repeat_video = [call for call in telegram.calls if isinstance(call, SendVideo)][-1]
    assert repeat_video.video == "intro"
    assert await fsm.get_state() is None
    await fsm.set_state(owner_bot.ReconnectBotState.waiting_for_token)
    await fsm.update_data(destination_bot_id=77, catalog_template_id=3)
    await send_text("/start add_bot")
    connection_anchor = state()["message_id"]
    assert connection_anchor != new_anchor and new_anchor not in telegram.messages
    assert "Подключение бота · шаг 1 из 3" in (telegram.messages[connection_anchor].text or "")
    assert await fsm.get_state() == owner_bot.AddBotState.waiting_for_token.state
    assert await fsm.get_data() == {}
    assert managed.audience_captcha_enabled is False and captcha_mutation.await_count == 2
    await click("cancel")
    assert await fsm.get_state() is None and await fsm.get_data() == {}
    assert "Действие отменено" in (telegram.messages[connection_anchor].text or "")
    await send_text("/start add_bot")
    assert await fsm.get_state() == owner_bot.AddBotState.waiting_for_token.state
    await send_text("/start")
    assert await fsm.get_state() is None and await fsm.get_data() == {}
    assert telegram.messages[state()["message_id"]].video is not None

    blocked = "Содержимое доступно через заявку на настройку #12."
    ensure_flow.side_effect = ContentSetupLocked(blocked)
    open_draft.reset_mock()
    await click("menu:bots")
    await click("bot:7")
    await click("msg:7")
    assert blocked in (telegram.messages[state()["message_id"]].text or "")
    assert isinstance(telegram.calls[-1], AnswerCallbackQuery)
    open_draft.assert_not_awaited()
    await click("menu:home")
    assert "добро пожаловать" in (telegram.messages[state()["message_id"]].text or "")
    await client.session.close()


@pytest.mark.asyncio
async def test_legacy_guide_accepts_middleware_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    from aiogram.dispatcher.event.handler import HandlerObject

    answer = AsyncMock()
    monkeypatch.setattr(owner_bot, "owner_answer", answer)
    message = Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=11, type="private"))
    client = Bot("100:TEST", session=TelegramSession())
    callback = CallbackQuery(id="legacy", chat_instance="test", from_user=User(
        id=11, is_bot=False, first_name="Owner"), message=message, data="guide:legacy").as_(client)
    owner = Owner(id=1, telegram_id=11)
    await HandlerObject(owner_bot.guide).call(callback, owner=owner)
    answer.assert_awaited_once()
    assert answer.await_args is not None
    assert "Старый гайд заменён видеообучением" in answer.await_args.args[1]
    await client.session.close()


@pytest.mark.asyncio
async def test_captcha_setting_is_owner_scoped_and_repeated_state_preserves_cutover() -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    from gramly_welcome.owner_repository import set_audience_captcha

    database = AsyncMock(spec=AsyncSession)
    bot = ManagedBot(id=7, owner_id=1, telegram_id=77, audience_captcha_enabled=False)
    database.scalar.return_value = bot
    assert await set_audience_captcha(database, owner_id=1, bot_id=7, enabled=True) is bot
    cutoff = bot.audience_captcha_enabled_at
    assert cutoff is not None and bot.audience_captcha_enabled
    assert database.add.call_count == 1
    event = database.add.call_args.args[0]
    assert event.owner_id == 1 and event.bot_id == 7 and event.context == {"enabled": True}
    assert await set_audience_captcha(database, owner_id=1, bot_id=7, enabled=True) is bot
    assert bot.audience_captcha_enabled_at == cutoff and database.add.call_count == 1
    assert await set_audience_captcha(database, owner_id=1, bot_id=7, enabled=False) is bot
    assert not bot.audience_captcha_enabled and bot.audience_captcha_enabled_at == cutoff
    assert database.add.call_count == 2
    database.scalar.return_value = None
    assert await set_audience_captcha(database, owner_id=2, bot_id=7, enabled=True) is None
    assert database.add.call_count == 2
    assert database.scalar.await_args is not None
    query = database.scalar.await_args.args[0]
    assert "FOR UPDATE" in str(query)
    assert query.compile().params == {"id_1": 7, "owner_id_1": 2}


@pytest.mark.asyncio
async def test_captcha_callback_denies_foreign_bot_without_render_or_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    database = AsyncMock(spec=AsyncSession)
    database.__aenter__.return_value = database
    monkeypatch.setattr(owner_bot, "session_factory", lambda: database)
    mutation = AsyncMock(return_value=None)
    render = AsyncMock()
    monkeypatch.setattr(owner_bot, "set_audience_captcha", mutation)
    monkeypatch.setattr(owner_bot, "send_bot_more", render)
    telegram = TelegramSession()
    client = Bot("100:TEST", session=telegram)
    callback = CallbackQuery(id="captcha", chat_instance="test", from_user=User(
        id=22, is_bot=False, first_name="Other owner"), data="bot-captcha:7:1").as_(client)
    try:
        await owner_bot.set_bot_captcha(callback, Owner(id=2, telegram_id=22))
        assert mutation.await_args is not None
        assert mutation.await_args.kwargs == {"owner_id": 2, "bot_id": 7, "enabled": True}
        database.commit.assert_not_awaited()
        render.assert_not_awaited()
        assert len(telegram.calls) == 1
        assert isinstance(telegram.calls[0], AnswerCallbackQuery)
        assert telegram.calls[0].show_alert and telegram.calls[0].text == "Нет доступа."
    finally:
        await client.session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("price", ["419.00", "735.50"])
async def test_subscription_menu_compact_buttons_keep_dynamic_prices_and_callbacks(
    monkeypatch: pytest.MonkeyPatch, price: str,
) -> None:
    from decimal import Decimal

    from sqlalchemy.ext.asyncio import AsyncSession

    from gramly_welcome.billing_offers import business_quote
    from gramly_welcome.models import Plan

    database = AsyncMock(spec=AsyncSession)
    database.__aenter__.return_value = database
    plan = Plan(id=2, slug="business", price_rub=Decimal(price), price_xtr=190)
    database.scalar.side_effect = [plan, None]
    database.scalars.return_value = SimpleNamespace(all=lambda: [])
    database.get.return_value = None
    monkeypatch.setattr(owner_bot, "session_factory", lambda: database)
    monkeypatch.setattr(owner_bot, "access_for_owner", AsyncMock(return_value=SimpleNamespace(
        plan_slug="free", ends_at=None)))
    monkeypatch.setattr(owner_bot, "feature_flag_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(owner_bot, "private_manager", AsyncMock(return_value=7))
    monkeypatch.setattr(owner_bot, "payment_method_ready", lambda *_: True)
    render = AsyncMock()
    monkeypatch.setattr(owner_bot, "answer_with_ui_fallback", render)
    message = Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=11, type="private"))
    await owner_bot.subscription_menu(message, Owner(id=1, telegram_id=11, first_name="Owner"))
    assert render.await_args is not None
    text = render.await_args.args[1]
    keyboard = render.await_args.kwargs["reply_markup"].inline_keyboard
    assert len(text) < 320
    assert "Business+ · $15 за 7 дней" in text and "приветственного бота и цепочки менеджером" in text
    assert "30/90/180/360" not in text and "5/10/15" not in text and "реклама" not in text
    for row, months in zip(keyboard[:4], (1, 3, 6, 12), strict=True):
        assert len(row) == 2
        assert row[0].callback_data == f"pay:stars:{months}"
        assert row[1].callback_data == f"pay:crypto:{months}"
        assert str(business_quote(plan, months)["xtr"]) in row[0].text
        assert owner_bot._subscription_amount(business_quote(plan, months)["rub"]) in row[1].text
        assert all(button.text.startswith(f"{months} мес. · ") and len(button.text) <= 22 for button in row)
    buttons = {button.callback_data: button for row in keyboard for button in row}
    assert buttons["pay:private"].text == "Business+ · $15 / нед."
    assert "wallet:quote:business:1" in buttons and "menu:wallet" in buttons
    database.commit.assert_not_awaited()


@pytest.mark.parametrize("method,months,recurring", [
    ("telegram_stars", 1, True), ("telegram_stars", 3, False),
    ("crypto_pay", 1, True), ("crypto_pay", 12, False),
])
def test_checkout_copy_discloses_frozen_amount_discount_term_and_renewal(
    method: str, months: int, recurring: bool,
) -> None:
    from decimal import Decimal

    from gramly_welcome.billing_offers import BUSINESS_DISCOUNTS
    from gramly_welcome.models import Payment

    discount = BUSINESS_DISCOUNTS[months]
    payment = Payment(offer="business", period_days=months * 30, original_amount=Decimal("321"),
        amount_rub=Decimal("111"), purchase_snapshot={"amount": "4273.80", "fiat": "RUB",
            "discount_percent": discount, "recurring": recurring})
    text = owner_bot._checkout_offer_details(payment, method=method)
    assert f"{months * 30} дней" in text
    assert ("321 Stars" if method == "telegram_stars" else "4273,8 ₽") in text
    if discount:
        assert f"Скидка {discount}% уже учтена" in text
    if method == "telegram_stars" and recurring:
        assert "Автопродление каждые 30 дней" in text
        assert "Отключить" in text and "списке подписок Stars" in text
    else:
        assert "Разовая оплата, без автопродления" in text
    if months > 1:
        assert "Прежнее автопродление Stars отключим" in text
    assert "уберём рекламу" not in text and "включим ротацию" not in text


def test_private_checkout_copy_uses_invoice_snapshot_and_manual_renewal() -> None:
    from decimal import Decimal

    from gramly_welcome.models import Payment

    payment = Payment(offer="private_weekly", period_days=7, amount_rub=Decimal("1440"),
        purchase_snapshot={"amount": "15.00", "fiat": "USD"})
    text = owner_bot._checkout_offer_details(payment, method="crypto_pay")
    assert "Business+ · 7 дней" in text and "15 $" in text
    assert "оплачивается вручную" in text and "отменить или возобновить" in text
    assert "Все возможности Business" in text and "Менеджер настроит приветственного бота и приветственную цепочку" in text
    assert "вам не нужно заниматься настройками" in text
    assert "1440" not in text and "Скидка" not in text
