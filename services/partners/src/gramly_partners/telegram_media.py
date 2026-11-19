"""Reuse Telegram media only after the caller verifies the current delivery access."""
import asyncio
import hashlib
import json
import tempfile

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert

from . import media as storage
from .metrics import MEDIA_CACHE
from .models import TelegramMedia, utcnow
from .telegram import TelegramError


async def cached_send(sessions, settings, telegram, keyring, token, method, payload, media, before_send):
    kind = "video_note" if method == "sendVideoNote" else "photo"
    scope = hashlib.sha256(json.dumps([token, settings.telegram_api_base_url,
                                      settings.telegram_test_environment]).encode()).hexdigest()
    identity = (media.id, scope, kind)
    cached, file_id = None, None
    try:
        async with asyncio.timeout(.5), sessions() as session:
            cached = await session.get(TelegramMedia, identity)
        if cached:
            file_id = keyring.decrypt(cached.file_id_ciphertext)
    except Exception:
        MEDIA_CACHE.labels(kind, "read_error").inc()
    if file_id:
        MEDIA_CACHE.labels(kind, "hit").inc()
        if not await before_send():
            return None, "cancelled"
        fields = dict(payload)
        if method == "editMessageMedia":
            fields["media"] = {"type": "photo", "media": file_id,
                               "caption": fields.pop("caption"), "parse_mode": fields.pop("parse_mode")}
        else:
            fields[kind] = file_id
        try:
            return await telegram.call(token, method, fields), "warm"
        except TelegramError as exc:
            if exc.code != "telegram_file_invalid":
                raise
            MEDIA_CACHE.labels(kind, "invalid").inc()
            try:
                async with asyncio.timeout(.5), sessions() as session, session.begin():
                    await session.execute(delete(TelegramMedia).where(
                        TelegramMedia.media_id == media.id, TelegramMedia.scope == scope, TelegramMedia.kind == kind,
                        TelegramMedia.file_id_ciphertext == cached.file_id_ciphertext))
            except Exception:
                MEDIA_CACHE.labels(kind, "write_error").inc()
    else:
        MEDIA_CACHE.labels(kind, "miss").inc()
    with tempfile.TemporaryFile() as file:
        client = getattr(telegram, "media_client", None)
        if client is None:
            await storage.download_video(settings, media, file)
        else:
            await storage.download_video(settings, media, file, client=client)
        if not await before_send():
            return None, "cancelled"
        fields = dict(payload)
        if kind == "photo":
            fields["_photo_mime"] = media.content_type
        result = await telegram.call(token, method, fields, video=file)
    value = {}
    if isinstance(result, dict):
        if kind == "video_note":
            value = result.get("video_note", {})
        else:
            value = max(result.get("photo", []),
                        key=lambda item: item.get("width", 0) * item.get("height", 0), default={})
    file_id = value.get("file_id")
    if isinstance(file_id, str) and 0 < len(file_id) <= 2048:
        try:
            async with asyncio.timeout(.5), sessions() as session, session.begin():
                values = {"file_id_ciphertext": keyring.encrypt(file_id), "updated_at": utcnow()}
                await session.execute(insert(TelegramMedia).values(media_id=media.id, scope=scope, kind=kind, **values)
                    .on_conflict_do_update(index_elements=[TelegramMedia.media_id, TelegramMedia.scope, TelegramMedia.kind],
                                           set_=values))
        except Exception:
            # Cache failure must never retry a successful Telegram send.
            MEDIA_CACHE.labels(kind, "write_error").inc()
    return result, "cold"
