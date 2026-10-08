from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from gramly_welcome import telegram_delivery
from gramly_welcome.audience import (
    CAPTCHA_EMOJI,
    ClientMessageContext,
    answer_challenge,
    build_subscribe_token,
    captcha_callback,
    client_message_text,
    verify_subscribe_token,
)
from gramly_welcome.broadcasts import validate_broadcast_content
from gramly_welcome.content_service import ContentValidationError
from gramly_welcome.crypto import TokenKeyring
from gramly_welcome.models import ClientMessage, Contact, ManagedBot


def test_subscribe_token_is_bound_to_step_and_bot_secret() -> None:
    token = build_subscribe_token(42, 17, "bot-specific-secret")

    assert verify_subscribe_token(token, "bot-specific-secret") == (42, 17)
    assert verify_subscribe_token(token, "another-bot-secret") is None
    assert verify_subscribe_token(token.replace("42", "43", 1), "bot-specific-secret") is None
    assert verify_subscribe_token(token.replace("17", "18", 1), "bot-specific-secret") is None
    assert verify_subscribe_token("sub_invalid", "bot-specific-secret") is None
    assert verify_subscribe_token(token.rsplit("_", 1)[0] + "_⭐", "bot-specific-secret") is None
    assert verify_subscribe_token(token.rsplit("_", 1)[0] + "_\ud800", "bot-specific-secret") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", CAPTCHA_EMOJI)
async def test_emoji_challenge_passes_once(answer: str) -> None:
    now = datetime.now(UTC)
    challenge = SimpleNamespace(status="pending", answer=answer, attempts=0, created_at=now,
                                expires_at=now + timedelta(minutes=10), step_id=1, source_channel_id=2)
    session = AsyncMock(spec=AsyncSession)
    session.scalar.side_effect = [challenge, 17, challenge]
    session.get.return_value = SimpleNamespace(unsubscribed_at=None, consent_status="none", delivery_status="live")
    token = str(uuid4())
    assert await answer_challenge(session, bot_id=1, contact_id=17, public_token=token, answer=answer) == "passed"
    assert await answer_challenge(session, bot_id=1, contact_id=17, public_token=token, answer=answer) == "invalid"
    assert challenge.status == "passed" and challenge.attempts == 1
    session.add.assert_called_once()
    assert session.add.call_args.args[0].payload == {"kind": "consent_confirmed"}


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_emoji_challenge_wrong_or_expired_does_not_confirm(expired: bool) -> None:
    now = datetime.now(UTC)
    challenge = SimpleNamespace(status="pending", answer="⭐", attempts=0, created_at=now,
                                expires_at=now + timedelta(minutes=-1 if expired else 10))
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = challenge
    session.get.return_value = SimpleNamespace(unsubscribed_at=None, consent_status="none", delivery_status="live")
    result = await answer_challenge(session, bot_id=1, contact_id=17, public_token=str(uuid4()), answer="🦖")
    assert result == ("expired" if expired else "wrong")
    session.add.assert_not_called()
    session.scalar.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_unicode_captcha_answer_does_not_retry_or_confirm() -> None:
    now = datetime.now(UTC)
    challenge = SimpleNamespace(status="pending", answer="⭐", attempts=0, created_at=now,
                                expires_at=now + timedelta(minutes=10))
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = challenge
    session.get.return_value = SimpleNamespace(unsubscribed_at=None, consent_status="none", delivery_status="live")
    assert await answer_challenge(session, bot_id=1, contact_id=17,
                                  public_token=str(uuid4()), answer="\ud800") == "invalid"
    assert challenge.status == "pending" and challenge.attempts == 0
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_captcha_notice_preserves_emoji_and_only_promises_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    send = AsyncMock()

    @asynccontextmanager
    async def client(*_args: Any, **_kwargs: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(send_message=send)

    monkeypatch.setattr(telegram_delivery, "bot_client", client)
    context = ClientMessageContext(ClientMessage(payload={"kind": "captcha", "challenge": "synthetic",
        "answer": "⭐", "options": ["⭐", "🦖"]}), ManagedBot(token_ciphertext="synthetic"), Contact(telegram_id=1))
    await telegram_delivery.send_client_notice(context, cast(TokenKeyring, SimpleNamespace(decrypt=lambda _: "synthetic")))
    call = send.await_args
    assert call is not None and "/stop" in call.args[1] and "кнопкой в рассылке" not in call.args[1]
    assert call.kwargs["parse_mode"] == "HTML"
    assert [button.callback_data for button in call.kwargs["reply_markup"].inline_keyboard[0]] == [
        "consent:synthetic:⭐", "consent:synthetic:🦖",
    ]


def test_captcha_callback_and_service_messages_are_stable() -> None:
    assert captcha_callback("challenge-id", "🦖") == "consent:challenge-id:🦖"
    assert "/stop" in client_message_text({"kind": "consent_confirmed"})
    assert "отписались" in client_message_text({"kind": "unsubscribed"})


def test_broadcast_keeps_rich_text_buttons_and_link_preview_setting() -> None:
    content = {
        "payload": {
            "type": "text",
            "text": "Привет ✨",
            "entities": [
                {
                    "type": "custom_emoji",
                    "offset": 7,
                    "length": 1,
                    "custom_emoji_id": "5368324170671202286",
                }
            ],
            "link_preview_enabled": False,
        },
        "attachments": [],
        "keyboard": {
            "kind": "inline",
            "rows": [
                [
                    {
                        "text": "Открыть",
                        "action_type": "url",
                        "value": "https://gramly.tech",
                        "style": "primary",
                    },
                    {
                        "text": "Позже",
                        "action_type": "callback",
                        "value": "later",
                        "style": "danger",
                    },
                ]
            ],
        },
    }

    normalized = validate_broadcast_content(content)

    assert normalized["payload"]["link_preview_enabled"] is False
    assert normalized["payload"]["entities"][0]["custom_emoji_id"] == "5368324170671202286"
    assert [button["style"] for button in normalized["keyboard"]["rows"][0]] == [
        "primary",
        "danger",
    ]


def test_empty_broadcast_is_rejected() -> None:
    with pytest.raises(ContentValidationError, match="Добавьте текст или файл"):
        validate_broadcast_content(
            {"payload": {"type": "text", "text": ""}, "attachments": [], "keyboard": None}
        )
