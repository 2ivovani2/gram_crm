"""Upload a JPEG copy while retaining the original avatar asset unchanged."""
from __future__ import annotations

import logging
from io import BytesIO
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile, InputProfilePhotoStatic
from PIL import Image

logger = logging.getLogger(__name__)


async def set_profile_photo(token: str, avatar: Path) -> bool:
    try:
        output = BytesIO()
        with Image.open(avatar) as image:
            image.convert("RGB").save(output, format="JPEG", quality=95, subsampling=0)
        async with Bot(token) as bot:
            return await bot.set_my_profile_photo(InputProfilePhotoStatic(
                photo=BufferedInputFile(output.getvalue(), filename="gramly-avatar.jpg")), request_timeout=30)
    except (OSError, ValueError, TelegramAPIError) as exc:
        logger.warning("Bot avatar update unavailable class=%s", type(exc).__name__)
        return False
