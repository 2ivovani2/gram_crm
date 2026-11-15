import asyncio
import hashlib
import json
import os
import re
import ssl
import tempfile
from collections.abc import AsyncIterator
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

import boto3
import httpx
from anyio import CancelScope
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.credentials import Credentials
from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from .auth import AdminDep, MutationAdminDep, SessionDep, SettingsDep
from .models import IdempotencyRecord, Media
from .services import mutate
from .telegram import TelegramError

router = APIRouter(prefix="/api/admin/v1/partners/media", tags=["partners-media"])


async def download_video(settings, media: Media, target) -> None:
    if not 0 < media.size_bytes <= settings.media_max_bytes:
        raise TelegramError("media_size_invalid")
    if not settings.s3_access_key_id or not settings.s3_secret_access_key:
        raise TelegramError("media_unconfigured", retry_after=30)
    url = (settings.s3_endpoint_url.rstrip("/") + "/" + quote(settings.s3_bucket_name, safe="")
           + "/" + quote(media.storage_key, safe="/"))
    request = AWSRequest(method="GET", url=url)
    S3SigV4Auth(Credentials(settings.s3_access_key_id, settings.s3_secret_access_key),
               "s3", settings.s3_region_name).add_auth(request)
    context = ssl.create_default_context(cafile=os.environ.get("AWS_CA_BUNDLE"))
    size, digest = 0, hashlib.sha256()
    try:
        async with asyncio.timeout(15), httpx.AsyncClient(
            verify=context, trust_env=False, follow_redirects=False, timeout=5,
        ) as client:
            async with client.stream("GET", url, headers=dict(request.headers)) as response:
                if response.status_code != 200:
                    raise TelegramError("media_unavailable", retry_after=10)
                async for chunk in response.aiter_bytes(65536):
                    size += len(chunk)
                    if size > media.size_bytes:
                        raise TelegramError("media_size_invalid")
                    digest.update(chunk)
                    target.write(chunk)
    except (httpx.HTTPError, TimeoutError):
        raise TelegramError("media_unavailable", retry_after=10) from None
    expected = re.search(r"/([a-f0-9]{64})\.(?:mp4|jpg|png)$", media.storage_key)
    if size != media.size_bytes or (expected and digest.hexdigest() != expected[1]):
        raise TelegramError("media_integrity_invalid")
    target.seek(0)


def storage(settings):
    if not settings.s3_endpoint_url or not settings.s3_access_key_id or not settings.s3_secret_access_key:
        raise HTTPException(503, "Хранилище GramlyPartners не настроено")
    return boto3.client("s3", endpoint_url=settings.s3_endpoint_url, region_name=settings.s3_region_name,
                        aws_access_key_id=settings.s3_access_key_id,
                        aws_secret_access_key=settings.s3_secret_access_key,
                        # The S3 gateway requires the portable multipart profile, without AWS-only CRC32 negotiation.
                        config=Config(connect_timeout=2, read_timeout=10, retries={"max_attempts": 2},
                                      request_checksum_calculation="when_required",
                                      s3={"addressing_style": settings.s3_addressing_style}))


async def _drain_s3(task: asyncio.Task) -> None:
    # ASGI disconnects use level cancellation; draining must survive that scope too.
    with CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()


async def validate_video(path: str) -> None:
    try:
        process = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-show_entries",
            "format=format_name,duration:stream=codec_type,codec_name,width,height", "-of", "json", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        raise HTTPException(503, "Проверка видео временно недоступна") from None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=10)
    except BaseException:
        process.kill()
        await process.wait()
        raise
    try:
        info = json.loads(stdout)
        videos = [stream for stream in info.get("streams", []) if stream.get("codec_type") == "video"]
        duration = float(info["format"]["duration"])
        if (process.returncode or "mp4" not in info["format"]["format_name"].split(",")
                or len(videos) != 1 or not 0 < duration <= 60
                or videos[0].get("width", 0) <= 0 or videos[0].get("width") != videos[0].get("height")
                or videos[0].get("codec_name") != "h264"):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise HTTPException(422, "Нужен квадратный MP4/H.264 длительностью до 60 секунд") from None


async def validate_photo(path: str) -> tuple[str, str]:
    with open(path, "rb") as handle:
        magic = handle.read(8)
    allowed = ("jpg", "image/jpeg", "mjpeg") if magic.startswith(b"\xff\xd8\xff") else (
        ("png", "image/png", "png") if magic == b"\x89PNG\r\n\x1a\n" else None)
    if allowed:
        process = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-show_entries",
            "stream=codec_name,width,height", "-of", "json", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=10)
        except BaseException:
            process.kill()
            await process.wait()
            raise
        streams = json.loads(stdout).get("streams", []) if process.returncode == 0 else []
        if len(streams) == 1:
            width, height = streams[0].get("width", 0), streams[0].get("height", 0)
            if (streams[0].get("codec_name") == allowed[2] and 0 < min(width, height)
                    and width + height <= 10000 and max(width, height) <= 20 * min(width, height)):
                return allowed[:2]
    raise HTTPException(422, "Добавьте фотографию JPEG или PNG подходящего размера")


@router.post("")
async def upload(request: Request, admin: MutationAdminDep, session: SessionDep,
                 settings: SettingsDep, kind: str = "video") -> dict:
    if kind not in {"video", "photo"}:
        raise HTTPException(422, "Неизвестный тип файла")
    # Bound the complete multipart body before Starlette parses/spools it.
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > settings.media_max_bytes + 65536:
        raise HTTPException(413, "Файл превышает допустимый размер")
    slots = getattr(request.app.state, "partners_media_slots", None)
    if slots is None:
        # Assignment occurs before yielding, so all requests in this app share the configured bulkhead.
        slots = request.app.state.partners_media_slots = asyncio.Semaphore(settings.media_upload_concurrency)
    try:
        async with asyncio.timeout(120):
            async with slots:
                return await _upload(request, admin, session, settings, kind=kind)
    except TimeoutError:
        raise HTTPException(408, "Загрузка заняла слишком долго") from None


async def _upload(request, admin, session, settings, *, kind="video") -> dict:
    limit = min(settings.media_max_bytes, 8 * 1024 * 1024) if kind == "photo" else settings.media_max_bytes
    # Bound chunked multipart input while Starlette spools files to disk.
    original_receive = request._receive
    received = 0
    async def bounded_receive():
        nonlocal received
        message = await original_receive()
        received += len(message.get("body", b""))
        if received > limit + 65536:
            raise HTTPException(413, "Файл превышает допустимый размер")
        return message
    request._receive = bounded_receive
    async with request.form(max_files=1, max_fields=0, max_part_size=limit) as form:
        file = form.get("file")
        if not isinstance(file, UploadFile) and not (hasattr(file, "read") and hasattr(file, "filename")):
            raise HTTPException(422, "Добавьте один файл")
        size = 0
        digest = hashlib.sha256()
        with tempfile.NamedTemporaryFile(suffix=".mp4") as handle:
            while chunk := await file.read(256 * 1024):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, "Файл превышает допустимый размер")
                digest.update(chunk)
                handle.write(chunk)
            handle.flush()
            if not size:
                raise HTTPException(422, "Пустой файл")
            if kind == "photo":
                extension, mime = await validate_photo(handle.name)
            else:
                await validate_video(handle.name)
                extension, mime = "mp4", "video/mp4"
            content_hash = digest.hexdigest()
            scope, body = f"admin:{admin.username}", {"sha256": content_hash, "kind": kind} if kind == "photo" else {"sha256": content_hash}
            key = request.headers.get("Idempotency-Key", "")
            if not 8 <= len(key) <= 128 or any(ord(c) < 32 for c in key):
                raise HTTPException(422, "Требуется Idempotency-Key длиной 8–128 символов")
            fingerprint = hashlib.sha256(json.dumps({"path": request.url.path, "body": body}, sort_keys=True,
                                                    separators=(",", ":")).encode()).hexdigest()
            try:
                previous = await session.get(IdempotencyRecord, (scope, key))
                receipt = (previous.request_hash, previous.response or {}) if previous else None
                await session.close()
                if receipt:
                    if receipt[0] != fingerprint:
                        raise HTTPException(409, "Этот ключ уже использован для другого действия")
                    return receipt[1]
                # A retry writes identical bytes; a conflicting payload cannot overwrite accepted media.
                media_id = str(uuid5(NAMESPACE_URL, json.dumps([scope, key], separators=(",", ":"))))
                storage_key = f"partners/catalog/{media_id}/{content_hash}.{extension}"
                async def operation() -> dict:
                    session.add(Media(id=media_id, storage_key=storage_key, size_bytes=size,
                                      content_type=mime, uploaded_by=admin.username))
                    prefix = "/api/admin/v1/partners"
                    return {"id": media_id, "preview_url": f"{prefix}/media/{media_id}",
                            "size_bytes": size, "content_type": mime}
                client = storage(settings)
                handle.seek(0)
                upload_task = asyncio.create_task(asyncio.to_thread(
                    client.upload_fileobj, handle, settings.s3_bucket_name, storage_key,
                    ExtraArgs={"ContentType": mime}))
                try:
                    await asyncio.shield(upload_task)
                except BaseException:
                    await _drain_s3(upload_task)
                    raise
                finally:
                    client.close()
                return await mutate(request, session, scope, body, operation,
                                    actor=admin.username, resource="media")
            except HTTPException:
                raise
            except Exception:
                # The commit can be unknown: keep the object and replay the same key.
                raise HTTPException(503, "Не удалось сохранить файл. Повторите загрузку с тем же ключом") from None


@router.get("/{media_id}")
async def preview(media_id: str, admin: AdminDep, session: SessionDep, settings: SettingsDep):
    row = await session.get(Media, media_id)
    if not row:
        raise HTTPException(404, "Файл не найден")
    storage_key, content_type = row.storage_key, row.content_type
    await session.close()
    client = storage(settings)
    get_task = asyncio.create_task(asyncio.to_thread(client.get_object, Bucket=settings.s3_bucket_name, Key=storage_key))
    try:
        result = await asyncio.shield(get_task)
    except BaseException as exc:
        await _drain_s3(get_task)
        try:
            if not get_task.cancelled() and get_task.exception() is None:
                get_task.result()["Body"].close()
        finally:
            client.close()
        if isinstance(exc, Exception):
            raise HTTPException(503, "Файл временно недоступен") from None
        raise
    closed = False
    def close():
        nonlocal closed
        if not closed:
            closed = True
            try:
                result["Body"].close()
            finally:
                client.close()
    async def chunks() -> AsyncIterator[bytes]:
        try:
            while True:
                read_task = asyncio.create_task(asyncio.to_thread(result["Body"].read, 256 * 1024))
                try:
                    chunk = await asyncio.shield(read_task)
                except BaseException:
                    await _drain_s3(read_task)
                    raise
                if not chunk:
                    break
                yield chunk
        finally:
            close()
    return StreamingResponse(chunks(), media_type=content_type, background=BackgroundTask(close),
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Content-Disposition": "inline"})
