from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import httpx
from aiogram import Bot
from aiogram.types import BotCommand, MenuButtonWebApp, WebAppInfo

from .config import get_settings

logger = logging.getLogger(__name__)


async def _set_profile_photo(token: str) -> bool:
    avatar = Path("/app/assets/gramlyhello-avatar.png")
    if not avatar.exists():
        logger.warning("GramlyHello profile avatar is missing: %s", avatar)
        return False
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                f"https://api.telegram.org/bot{token}/setMyProfilePhoto",
                data={"photo": json.dumps({"type": "static", "photo": "attach://avatar"})},
                files={"avatar": (avatar.name, avatar.read_bytes(), "image/png")},
            )
            payload = response.json()
    except (httpx.HTTPError, ValueError, OSError):
        logger.warning("Could not update GramlyHello profile avatar", exc_info=True)
        return False
    if not response.is_success or not payload.get("ok"):
        logger.warning("Telegram rejected GramlyHello profile avatar: %s", payload.get("description"))
        return False
    return True


async def reconcile() -> None:
    settings = get_settings()
    if not settings.interface_bot_token or not settings.interface_webhook_secret:
        raise RuntimeError("Interface bot token and webhook secret are required")
    async with Bot(settings.interface_bot_token) as bot:
        await bot.set_my_name(name="Gramly")
        await bot.set_my_short_description(
            short_description="Персональные приветствия новым участникам Telegram-канала."
        )
        await bot.set_my_description(
            description=(
                "Gramly встречает новых участников от имени вашего бота: принимает заявки "
                "и отправляет персональные сообщения с медиа, кнопками и задержками.\n\n"
                "Сайт — https://gramly.tech\n"
                "Нажмите «Запустить», чтобы создать первое приветствие."
            )
        )
        await bot.set_my_commands(
            commands=[
                BotCommand(command="start", description="Открыть главное меню"),
                BotCommand(command="help", description="Инструкции и советы"),
            ]
        )
        await bot.set_webhook(
            f"{settings.public_service_base_url.rstrip('/')}/webhook/",
            ip_address=settings.webhook_ip_address or None,
            secret_token=settings.interface_webhook_secret,
            allowed_updates=[
                "message",
                "callback_query",
                "my_chat_member",
                "chat_member",
                "pre_checkout_query",
            ],
            drop_pending_updates=False,
            max_connections=40,
        )
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="Открыть Gramly",
                web_app=WebAppInfo(url=settings.mini_app_url),
            )
        )
    await _set_profile_photo(settings.interface_bot_token)


def run() -> None:
    asyncio.run(reconcile())
