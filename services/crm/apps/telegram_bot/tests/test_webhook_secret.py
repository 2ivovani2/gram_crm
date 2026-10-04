from unittest.mock import AsyncMock, Mock

import pytest
from django.test import RequestFactory, override_settings

from apps.telegram_bot.webhook import TelegramWebhookView


@pytest.mark.asyncio
@pytest.mark.parametrize("secret,header", [("", ""), ("", "spoof"), ("configured", ""), ("configured", "wrong")])
async def test_unconfigured_or_wrong_secret_fails_before_parsing(secret, header):
    request = RequestFactory().post("/webhook/", data=b"invalid json", content_type="application/json",
                                    HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN=header)
    with override_settings(TELEGRAM_WEBHOOK_SECRET=secret):
        response = await TelegramWebhookView.as_view()(request)
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_configured_secret_accepts_legitimate_update(monkeypatch):
    from apps.telegram_bot import bot
    dispatcher = Mock(feed_update=AsyncMock())
    monkeypatch.setattr(bot, "get_bot", Mock(return_value=Mock()))
    monkeypatch.setattr(bot, "get_dispatcher", AsyncMock(return_value=dispatcher))
    request = RequestFactory().post("/webhook/", data=b'{"update_id": 1}', content_type="application/json",
                                    HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN="configured")
    with override_settings(TELEGRAM_WEBHOOK_SECRET="configured"):
        response = await TelegramWebhookView.as_view()(request)
    assert response.status_code == 200
    dispatcher.feed_update.assert_awaited_once()
