"""Explicit owner-bot reconciliation; read-only unless --apply is supplied."""
import argparse
import asyncio
import json
from pathlib import Path

import httpx

from .bot import ICONS
from .circles_ui import LEGAL_DOCUMENTS
from .config import Settings, get_settings
from .telegram import Telegram, TelegramError


async def reconcile(settings: Settings, telegram: Telegram, *, apply: bool, avatar: Path | None = None) -> dict:
    if not settings.interface_bot_token or len(settings.interface_webhook_secret) < 32:
        raise ValueError("Configure owner bot and a webhook secret of at least 32 characters")
    if not settings.public_webhook_base_url.startswith("https://") or not settings.mini_app_url.startswith("https://"):
        raise ValueError("Telegram requires the configured HTTPS Partners origin")
    if avatar is not None and (not settings.circles_enabled or not apply or not avatar.is_file()):
        raise ValueError("Provide an existing PNG only with --apply in Circles mode")
    path = f"/webhooks/interfaces/{settings.interface_bot_id}" if settings.circles_enabled and settings.retired_interface_bot_id else "/webhooks/owner"
    expected = settings.public_webhook_base_url.rstrip("/") + path
    me = await telegram.call(settings.interface_bot_token, "getMe")
    if settings.circles_enabled and (not settings.interface_bot_username or
            me.get("username", "").lower() != settings.interface_bot_username.lstrip("@").lower()):
        raise ValueError("Configured storefront username does not match this bot")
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
            "allowed_updates": ["message", "callback_query", "pre_checkout_query", *(["my_chat_member", "chat_join_request"] if settings.circles_enabled else [])], "max_connections": 10,
        })
        if settings.circles_enabled:
            token = settings.interface_bot_token
            for language in ("", "ru"):
                await telegram.call(token, "setMyName", {"name": "Кружочки", "language_code": language})
                await telegram.call(token, "setMyDescription", {
                    "description": "Кружки, анкеты авторов и пакеты просмотров.", "language_code": language,
                })
                await telegram.call(token, "setMyShortDescription", {
                    "short_description": "Магазин кружков в Telegram", "language_code": language,
                })
                await telegram.call(token, "setMyCommands", {"language_code": language, "commands": [
                    {"command": "start", "description": "Главное меню"},
                    {"command": "catalog", "description": "Открыть ленту"},
                    {"command": "purchases", "description": "Мои покупки"},
                    {"command": "paysupport", "description": "Поддержка покупок"},
                    *({"command": command[1:], "description": title}
                      for command, (title, _) in LEGAL_DOCUMENTS.items()),
                ]})
            await telegram.call(token, "setChatMenuButton", {"menu_button": {"type": "commands"}})
            if avatar:
                with avatar.open("rb") as photo:
                    if await telegram.call(token, "setMyProfilePhoto", profile_photo=photo) is not True:
                        raise ValueError("Telegram did not confirm the avatar update")
        else:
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
    parser.add_argument("--avatar", type=Path)
    args = parser.parse_args()

    async def execute() -> dict:
        settings = get_settings()
        async with httpx.AsyncClient(follow_redirects=False) as client:
            return await reconcile(settings, Telegram(client, settings.telegram_api_base_url,
                                                       test_environment=settings.telegram_test_environment),
                                   apply=args.apply, avatar=args.avatar)

    try:
        print(json.dumps(asyncio.run(execute())))
    except (ValueError, TelegramError) as exc:
        parser.exit(1, f"Owner webhook reconciliation stopped: {exc}\n")


if __name__ == "__main__":
    run()
