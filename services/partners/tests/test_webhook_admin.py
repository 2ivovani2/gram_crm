import json

import httpx
import pytest

from gramly_partners.config import Settings
from gramly_partners.telegram import Telegram
from gramly_partners.webhook_admin import reconcile


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("circles_enabled", [False, True])
async def test_owner_webhook_requires_explicit_apply_and_never_puts_secret_in_url(apply, circles_enabled):
    settings = Settings(interface_bot_token="123:test-only", interface_webhook_secret="s" * 32,
                        interface_bot_username="test_bot", circles_enabled=circles_enabled)
    methods = []
    command_lists = {}
    remote = {"url": ""}
    def handler(request):
        method = request.url.path.rsplit("/", 1)[-1]
        methods.append(method)
        result = True
        if method == "getMe":
            result = {"username": "test_bot"}
        elif method == "getWebhookInfo":
            result = {"url": remote["url"]}
        elif method == "getCustomEmojiStickers":
            result = [{"custom_emoji_id": value} for value in json.loads(request.content)["custom_emoji_ids"]]
        elif method == "setWebhook":
            payload = json.loads(request.content)
            assert settings.interface_webhook_secret not in payload["url"]
            assert payload["secret_token"] == settings.interface_webhook_secret
            assert payload["allowed_updates"] == ["message", "callback_query", "pre_checkout_query",
                                                   *(["my_chat_member", "chat_join_request"] if circles_enabled else [])]
            remote["url"] = payload["url"]
        elif method == "setMyCommands":
            payload = json.loads(request.content)
            command_lists[payload.get("language_code", "")] = {item["command"] for item in payload["commands"]}
        return httpx.Response(200, json={"ok": True, "result": result})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await reconcile(settings, Telegram(client), apply=apply)
    assert result["premium_icons_verified"] and result["applied"] == apply
    assert ("setWebhook" in methods) == apply
    assert settings.interface_bot_token not in json.dumps(result)
    if apply and circles_enabled:
        assert command_lists.keys() == {"", "ru"}
        for commands in command_lists.values():
            assert {"privacy", "terms"} <= commands
            assert "stop" not in commands and "notifications" not in commands


async def test_owner_reconciliation_refuses_foreign_webhook_even_with_apply():
    settings = Settings(interface_bot_token="123:test-only", interface_webhook_secret="s" * 32)
    methods = []
    def handler(request):
        method = request.url.path.rsplit("/", 1)[-1]
        methods.append(method)
        return httpx.Response(200, json={"ok": True, "result": {"url": "https://foreign.test"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match="foreign webhook"):
            await reconcile(settings, Telegram(client), apply=True)
    assert methods == ["getMe", "getWebhookInfo"]
