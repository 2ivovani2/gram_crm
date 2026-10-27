from __future__ import annotations

import ast
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from aiogram.types import KeyboardButton, KeyboardButtonRequestChat, ReplyKeyboardMarkup

from gramly_welcome.bot_ui import DEFAULT_PREMIUM_EMOJI, plain_reply_markup
from gramly_welcome.owner_ui import _legacy_navigation, _navigation, owner_screen_text, screen_pages
from gramly_welcome.workers.notifications import notification_text_and_entities


def test_owner_copy_has_heading_and_premium_icon_without_duplicate_decoration() -> None:
    text = owner_screen_text("Счёт на пополнение\n\nВведите сумму от 3 USDT.")
    assert text.count("<tg-emoji") == 1
    assert "<b>Счёт на пополнение</b>" in text
    assert "<blockquote>Введите сумму от 3 USDT.</blockquote>" in text
    assert owner_screen_text(text) == text


def test_wallet_navigation_is_safe_but_purchase_callbacks_are_never_legacy() -> None:
    for action in ["menu:wallet", "wallet:topup", "wallet:history:all:0", "wallet:history:charges:3"]:
        assert _navigation(action) and _legacy_navigation(action)
    for action in ["wallet:pay:123", "wallet:add:5", "wallet:renew:business:1", "wallet:quote:business:1"]:
        assert not _legacy_navigation(action)


def test_only_native_channel_picker_constructs_a_reply_keyboard() -> None:
    src = Path(__file__).parents[1] / "src/gramly_welcome"
    calls = []
    for filename in ["owner_bot.py", "wallet_bot.py", "scenario_bot.py", "setup_bot.py"]:
        for node in ast.walk(ast.parse((src / filename).read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "KeyboardButton":
                calls.append((filename, {k.arg for k in node.keywords}))
    assert calls == [("owner_bot.py", {"text", "icon_custom_emoji_id", "request_chat"})]


def test_picker_fallback_keeps_native_channel_request() -> None:
    button = KeyboardButton(text="Выбрать канал", icon_custom_emoji_id=DEFAULT_PREMIUM_EMOJI["channel"],
        request_chat=KeyboardButtonRequestChat(request_id=17, chat_is_channel=True))
    markup = ReplyKeyboardMarkup(keyboard=[[button]], one_time_keyboard=True)
    fallback = plain_reply_markup(markup)
    assert fallback.keyboard[0][0].request_chat == button.request_chat
    assert fallback.keyboard[0][0].icon_custom_emoji_id is None
    assert fallback.one_time_keyboard


def test_receipt_entities_keep_authored_offsets_and_literal_html() -> None:
    body = "🙂 <не HTML> & текст"
    text, entities = notification_text_and_entities({"title": "Баланс пополнен", "body": body,
        "ui": {"quote_body": True, "emoji_key": "success"},
        "entities": [{"type": "bold", "offset": 3, "length": 8}]})
    assert text.endswith(body)
    shift = len(text.removesuffix(body).encode("utf-16-le")) // 2
    assert any(e.type == "custom_emoji" and e.offset == 0 for e in entities)
    assert any(e.type == "blockquote" and e.offset == shift for e in entities)
    assert any(e.type == "bold" and e.offset == shift + 3 for e in entities)


def test_long_quoted_screen_preserves_full_content() -> None:
    pages = screen_pages(owner_screen_text("<b>Инструкция</b>\n\n<blockquote>" + "Текст &amp; пример. " * 600 + "</blockquote>"))
    assert len(pages) > 1
    assert all(page.count("<blockquote>") == page.count("</blockquote>") for page in pages)


async def test_album_completion_uses_the_queue_without_direct_telegram_send(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from gramly_welcome import private_subscriptions
    from gramly_welcome.config import Settings
    from gramly_welcome.workers import delivery
    stopping = asyncio.Event()
    session = SimpleNamespace(execute=AsyncMock(), scalar=AsyncMock(return_value=7))
    @asynccontextmanager
    async def sessions() -> AsyncIterator[Any]:
        yield session
    async def complete(_session: Any, draft_id: int) -> None:
        assert draft_id == 10
        stopping.set()
    queued = AsyncMock()
    monkeypatch.setattr(delivery, "session_factory", sessions)
    monkeypatch.setattr(delivery, "finalize_due_albums", AsyncMock(return_value=[(10, 7, 3, 2)]))
    monkeypatch.setattr(delivery, "complete_album_notification", complete)
    monkeypatch.setattr(private_subscriptions, "queue_notice", queued)
    await delivery.album_notifications_loop(stopping, Settings(separate_owner_worker=True))
    queued.assert_awaited_once()
    assert queued.call_args.kwargs["ui"]["temporary"]
    assert queued.call_args.kwargs["ui"]["navigation"][0]["callback_data"] == "show-wdelay:3"


async def test_successful_wallet_purchase_returns_to_subscription_without_a_second_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from gramly_welcome import owner_bot, wallet, wallet_bot
    from gramly_welcome.models import Owner
    @asynccontextmanager
    async def sessions() -> AsyncIterator[Any]:
        yield object()
    callback = AsyncMock()
    callback.data = "wallet:pay:00000000-0000-0000-0000-000000000001"
    monkeypatch.setattr(wallet_bot, "independent_session", sessions)
    monkeypatch.setattr(wallet, "pay", AsyncMock(return_value=SimpleNamespace(activation="active")))
    monkeypatch.setattr(owner_bot, "_callback_message", lambda _callback: object())
    subscription = AsyncMock()
    monkeypatch.setattr(owner_bot, "subscription_menu", subscription)
    sender = AsyncMock()
    monkeypatch.setattr(wallet_bot, "send", sender)
    await wallet_bot.purchase(callback, Owner(id=1))
    subscription.assert_awaited_once()
    sender.assert_not_awaited()


def test_receipt_amount_is_bold_without_losing_quote_or_authored_entities() -> None:
    text, entities = notification_text_and_entities({"title": "Баланс пополнен", "body": "Сумма: +5.00 USDT.",
        "ui": {"receipt_key": "wallet:1", "quote_body": True}})
    amount = next(e for e in entities if e.type == "bold" and e.length == len("+5.00 USDT"))
    raw = text.encode("utf-16-le")
    assert raw[amount.offset*2:(amount.offset+amount.length)*2].decode("utf-16-le") == "+5.00 USDT"
    assert any(e.type == "blockquote" for e in entities)


async def test_ambiguous_invoice_still_tracks_its_operation(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager
    from decimal import Decimal
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from gramly_welcome import wallet, wallet_bot
    from gramly_welcome.models import Owner

    @asynccontextmanager
    async def sessions() -> AsyncIterator[Any]:
        yield object()
    monkeypatch.setattr(wallet_bot, "independent_session", sessions)
    monkeypatch.setattr(wallet_bot, "client", lambda: object())
    monkeypatch.setattr(wallet, "create_top_up", AsyncMock(return_value=SimpleNamespace(id="operation-1", amount=Decimal(3), invoice_url=None)))
    sender = AsyncMock()
    monkeypatch.setattr(wallet_bot, "send", sender)
    assert await wallet_bot.invoice(cast(Any, object()), Owner(id=1), "3", "key")
    assert sender.call_args.kwargs["operation_key"] == "wallet:operation-1"



def test_stars_currency_stays_readable_when_emoji_decoration_is_removed() -> None:
    from decimal import Decimal

    from gramly_welcome.models import Payment
    from gramly_welcome.owner_bot import _checkout_offer_details, owner_button

    payment = Payment(offer="business", period_days=30, original_amount=Decimal(101), original_currency="XTR",
        purchase_snapshot={"xtr": 101, "recurring": True})
    text = _checkout_offer_details(payment, method="telegram_stars")
    assert "Stars" in text and "⭐" not in text
    button = owner_button(text="Оплатить 101 Stars", callback_data="pay:stars:1")
    assert button.text == "Оплатить 101 Stars" and button.icon_custom_emoji_id
    formatted = owner_screen_text("⭐ <b>Счёт Telegram Stars</b>\n\nСтоимость: 101 Stars")
    assert "⭐" not in formatted and formatted.count("<tg-emoji") == 1
