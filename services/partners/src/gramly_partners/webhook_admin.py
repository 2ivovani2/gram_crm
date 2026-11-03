"""Explicit owner-bot reconciliation; read-only unless --apply is supplied."""
import argparse
import asyncio
import json

import httpx

from .bot import ICONS
from .config import Settings, get_settings
from .telegram import Telegram, TelegramError


async def reconcile(settings: Settings, telegram: Telegram, *, apply: bool) -> dict:
    if not settings.interface_bot_token or len(settings.interface_webhook_secret) < 32:
        raise ValueError("Configure owner bot and a webhook secret of at least 32 characters")
    if not settings.public_webhook_base_url.startswith("https://") or not settings.mini_app_url.startswith("https://"):
        raise ValueError("Telegram requires the configured HTTPS Partners origin")
    expected = settings.public_webhook_base_url.rstrip("/") + "/webhooks/owner"
    me = await telegram.call(settings.interface_bot_token, "getMe")
    info = await telegram.call(settings.interface_bot_token, "getWebhookInfo")
    if info.get("url") and info["url"] != expected:
        raise ValueError("Owner bot already has a foreign webhook; no changes made")
    icons_verified = False
    try:
        stickers = await telegram.call(settings.interface_bot_token, "getCustomEmojiStickers",
                                       {"custom_emoji_ids": list(set(ICONS.values()))})
        actual = {item.get("custom_emoji_id") for item in stickers}
        icons_verified = set(ICONS.values()) <= actual
    except TelegramError:
        pass  # Sending already has an ordinary-text fallback; decoration never blocks onboarding.
    if apply:
        await telegram.call(settings.interface_bot_token, "setWebhook", {
            "url": expected, "secret_token": settings.interface_webhook_secret,
            "allowed_updates": ["message", "callback_query", "pre_checkout_query"], "max_connections": 10,
        })
        await telegram.call(settings.interface_bot_token, "setMyCommands", {"commands": [
            {"command": "start", "description": "GramlyPartners — главное меню"},
        ]})
        await telegram.call(settings.interface_bot_token, "setChatMenuButton", {"menu_button": {
            "type": "web_app", "text": "Кабинет", "web_app": {"url": settings.mini_app_url},
        }})
        verified = await telegram.call(settings.interface_bot_token, "getWebhookInfo")
        if verified.get("url") != expected:
            raise ValueError("Telegram did not confirm the owner webhook")
    return {"bot_username": me.get("username", ""), "webhook_url": expected,
            "applied": apply, "premium_icons_verified": icons_verified}


def run() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    async def execute() -> dict:
        settings = get_settings()
        async with httpx.AsyncClient(follow_redirects=False) as client:
            return await reconcile(settings, Telegram(client, settings.telegram_api_base_url,
                                                       test_environment=settings.telegram_test_environment), apply=args.apply)

    try:
        print(json.dumps(asyncio.run(execute())))
    except (ValueError, TelegramError) as exc:
        parser.exit(1, f"Owner webhook reconciliation stopped: {exc}\n")


if __name__ == "__main__":
    run()
