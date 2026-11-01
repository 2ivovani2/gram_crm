from __future__ import annotations

import uuid
from typing import cast

import pytest
from aiogram.types import InlineKeyboardMarkup
from cryptography.fernet import Fernet

from gramly_welcome import telegram_delivery
from gramly_welcome.crypto import TokenKeyring
from gramly_welcome.join_activation import (
    ActivationContext,
    activation_token_digest,
    activation_token_valid,
    build_activation_token,
)
from gramly_welcome.models import Channel, Contact, JoinRequest, JoinRequestActivation, ManagedBot


def test_activation_token_is_stable_and_fits_telegram_start_parameter() -> None:
    public_id = uuid.uuid4()
    token = build_activation_token(public_id, "bot-path-secret")

    assert token == build_activation_token(public_id, "bot-path-secret")
    assert token.startswith(public_id.hex + "_")
    assert len("gramly_" + token) <= 64


def test_activation_token_is_bound_to_bot_and_stored_as_digest() -> None:
    public_id = uuid.uuid4()
    token = build_activation_token(public_id, "correct-secret")
    activation = JoinRequestActivation(
        public_id=public_id,
        token_digest=activation_token_digest(token),
    )
    bot = ManagedBot(path_secret="correct-secret")

    assert activation_token_valid(activation, bot, token)
    bot.path_secret = "another-secret"
    assert not activation_token_valid(activation, bot, token)
    bot.path_secret = "correct-secret"
    assert not activation_token_valid(activation, bot, token[:-1] + "x")
    assert not activation_token_valid(activation, bot, token[:-1] + "⭐")
    assert not activation_token_valid(activation, bot, token[:-1] + "\ud800")


@pytest.mark.asyncio
async def test_join_captcha_uses_owner_text_and_signed_native_button(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, object]] = []

    class FakeBot:
        def __init__(self, *, token: str, session: object = None) -> None:
            assert token == "plain-token"

        async def __aenter__(self) -> FakeBot:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def send_message(self, chat_id: int, text: str, **kwargs: object) -> None:
            sent.append({"chat_id": chat_id, "text": text, **kwargs})

    monkeypatch.setattr(telegram_delivery, "Bot", FakeBot)
    keyring = TokenKeyring(keys={1: Fernet(Fernet.generate_key())}, current_version=1)
    context = ActivationContext(
        activation=JoinRequestActivation(public_id=uuid.uuid4()),
        request=JoinRequest(user_chat_id=9988),
        bot=ManagedBot(
            public_id=uuid.uuid4(),
            path_secret="path-secret",
            username="customer_bot",
            audience_captcha_text="Подтвердите <18+>", audience_captcha_button_text="Мне есть 18 лет",
            token_ciphertext=keyring.encrypt("plain-token"),
        ),
        channel=Channel(connection_enabled=True, is_active=True, title="Тестовый канал"),
        contact=Contact(telegram_id=42),
    )

    await telegram_delivery.send_join_activation(
        context, keyring, activation_base_url="https://hello.gramly.tech/activate"
    )

    assert len(sent) == 1 and sent[0]["text"] == "Подтвердите <18+>"
    assert sent[0].get("parse_mode") is None
    markup = cast(InlineKeyboardMarkup, sent[0]["reply_markup"])
    button = markup.inline_keyboard[0][0]
    assert button.web_app is None and button.url is None
    assert button.text == "Мне есть 18 лет"
    assert button.callback_data is not None and button.callback_data.startswith("join:")
    assert len(button.callback_data.encode()) <= 64
