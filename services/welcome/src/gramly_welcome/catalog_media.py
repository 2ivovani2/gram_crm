"""Bounded, authenticated catalog media uploads; shared blobs are immutable."""
import asyncio
import hashlib
import re
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from .admin_api import AdminDep, MutationAdminDep, SettingsDep
from .storage import ObjectStorage

router = APIRouter(prefix="/api/admin/v1/catalog-media", tags=["welcome-admin-catalog"])
MAX_BYTES = 20 * 1024 * 1024


def identify(data: bytes, filename: str = "") -> tuple[str, str, set[str]]:
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg", "image/jpeg", {"photo"}
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image/png", {"photo"}
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif", "image/gif", {"animation"}
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp", "image/webp", {"photo", "sticker", "document"}
    if data[4:8] == b"ftyp":
        return "mp4", "video/mp4", {"video", "video_note", "animation"}
    if data.startswith(b"OggS"):
        return "ogg", "audio/ogg", {"voice", "audio"}
    if data.startswith(b"ID3") or (len(data) > 1 and data[0] == 255 and data[1] & 224 == 224):
        return "mp3", "audio/mpeg", {"audio"}
    if data.startswith(b"%PDF-"):
        return "pdf", "application/pdf", {"document"}
    if data.startswith(b"PK\x03\x04"):
        return "zip", "application/zip", {"document"}
    # Unknown formats are sent as Telegram documents. Never render their content inline.
    suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
    ext = suffix if re.fullmatch(r"[a-z0-9]{1,10}", suffix) else "bin"
    return ext, "application/octet-stream", {"document"}


@router.post("")
async def upload_media(request: Request, _admin: MutationAdminDep, settings: SettingsDep,
                       media_type: str = "auto") -> dict[str, Any]:
    return await store_media(request, settings, media_type)


async def store_media(request: Request, settings: Any, media_type: str = "auto",
                      prefix: str = "catalog/uploads",
                      before_upload: Callable[[dict[str, Any]], Awaitable[None]] | None = None) -> dict[str, Any]:
    limit = min(MAX_BYTES, settings.media_max_bytes)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, "Файл больше 20 МБ")
    size = 0
    digest = hashlib.sha256()
    with tempfile.TemporaryFile() as handle:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise HTTPException(413, "Файл больше 20 МБ")
            digest.update(chunk)
            await asyncio.to_thread(handle.write, chunk)
        if size == 0:
            raise HTTPException(422, "Пустой файл нельзя отправить в Telegram")
        handle.seek(0)
        original_name = re.sub(r"[\\/\x00-\x1f]", "_", unquote(request.headers.get("x-file-name", "")[:2048]))[:255]
        ext, mime, kinds = identify(handle.read(32), original_name)
        default = {"jpg":"photo", "png":"photo", "webp":"document", "gif":"animation",
                   "mp4":"video", "ogg":"voice", "mp3":"audio", "pdf":"document", "zip":"document"}.get(ext, "document")
        selected = default if media_type == "auto" else media_type
        if selected not in kinds:
            raise HTTPException(422, "Тип сообщения не соответствует формату файла")
        key = f"{prefix}/{digest.hexdigest()}.{ext}"
        descriptor = {"media_type": selected, "storage_key": key, "original_name": original_name or f"media.{ext}",
                      "mime_type": mime, "size": size, "payload": {}}
        if before_upload is not None:
            await before_upload(descriptor)
        handle.seek(0)
        storage = ObjectStorage(settings)
        try:
            upload = asyncio.create_task(asyncio.to_thread(
                storage.client.upload_fileobj, handle, storage.bucket, key, ExtraArgs={"ContentType": mime},
            ))
            try:
                await asyncio.shield(upload)
            except BaseException:
                # Keep file and quota alive until the S3 thread has stopped.
                await asyncio.gather(upload, return_exceptions=True)
                raise
        except Exception:
            raise HTTPException(503, "Хранилище временно недоступно. Повторите загрузку.") from None
    return descriptor


@router.get("/{filename}")
async def preview_media(filename: str, _admin: AdminDep, settings: SettingsDep) -> StreamingResponse:
    if not re.fullmatch(r"[a-f0-9]{64}\.[a-z0-9]{1,10}", filename):
        raise HTTPException(404, "Файл не найден")
    storage = ObjectStorage(settings)
    try:
        obj = await asyncio.to_thread(storage.client.get_object, Bucket=storage.bucket, Key="catalog/uploads/" + filename)
    except Exception:
        raise HTTPException(404, "Файл недоступен") from None
    async def chunks() -> AsyncIterator[bytes]:
        try:
            while chunk := await asyncio.to_thread(obj["Body"].read, 256 * 1024):
                yield chunk
        finally:
            obj["Body"].close()
    mime = obj.get("ContentType", "application/octet-stream")
    inline = mime in {"image/jpeg", "image/png", "image/webp", "image/gif", "video/mp4", "audio/ogg", "audio/mpeg"}
    return StreamingResponse(chunks(), media_type=mime, headers={"Cache-Control":"no-store",
        "X-Content-Type-Options":"nosniff", "Content-Disposition":
        "inline" if inline else "attachment"})
