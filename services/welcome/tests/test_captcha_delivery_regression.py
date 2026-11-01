from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from gramly_welcome.audience import ClientMessageContext
from gramly_welcome.config import Settings
from gramly_welcome.crypto import TokenKeyring
from gramly_welcome.models import ClientMessage, Contact, ManagedBot
from gramly_welcome.rate_limit import TelegramRateLimiter
from gramly_welcome.workers import delivery


@pytest.mark.asyncio
@pytest.mark.parametrize("current", ["disabled", "unsubscribed", "passed", "required"])
async def test_captcha_rechecks_settings_after_limiter(
    monkeypatch: pytest.MonkeyPatch, current: str,
) -> None:
    now = datetime.now(UTC)

    def context() -> ClientMessageContext:
        return ClientMessageContext(
            ClientMessage(id=9, bot_id=8, contact_id=7, attempts=1, payload={"kind": "captcha"}),
            ManagedBot(id=8, is_active=True, audience_captcha_enabled=True,
                       audience_captcha_enabled_at=now - timedelta(hours=1)),
            Contact(id=7, bot_id=8, telegram_id=123, bot_started=True,
                    personal_dialog_started_at=now, delivery_status="live", consent_status="none"),
        )

    original, fresh = context(), context()
    if current == "disabled":
        fresh.bot.audience_captcha_enabled = False
    elif current == "unsubscribed":
        fresh.contact.consent_status = "unsubscribed"
        fresh.contact.unsubscribed_at = now
    elif current == "passed":
        fresh.contact.consent_status = "active"
        fresh.contact.consented_at = now
    session = AsyncMock(spec=AsyncSession)

    @asynccontextmanager
    async def sessions() -> AsyncIterator[AsyncSession]:
        yield session

    load = AsyncMock(side_effect=[original, fresh])
    send, finish = AsyncMock(), AsyncMock()
    monkeypatch.setattr(delivery, "session_factory", sessions)
    monkeypatch.setattr(delivery, "load_client_message", load)
    monkeypatch.setattr(delivery, "send_client_notice", send)
    monkeypatch.setattr(delivery, "finish_client_message", finish)
    await delivery._process_client_message(
        9, "test-worker", cast(Settings, SimpleNamespace(max_attempts=3)),
        cast(TelegramRateLimiter, SimpleNamespace(acquire=AsyncMock(return_value=True))),
        cast(TokenKeyring, SimpleNamespace()),
    )
    assert finish.await_args is not None
    if current == "required":
        send.assert_awaited_once()
        assert finish.await_args.kwargs["success"] is True
    else:
        send.assert_not_awaited()
        assert finish.await_args.kwargs == {"success": False, "cancelled": True, "error": "captcha_not_required"}
