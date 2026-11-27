import asyncio
import hashlib
import json
import os
import re
import ssl
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from math import isfinite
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
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask

from .auth import AdminDep, MutationAdminDep, SessionDep, SettingsDep
from .metrics import STORAGE_DOWNLOAD
from .models import IdempotencyRecord, Media
from .services import mutate
from .telegram import TelegramError

CIRCLES_INPUT_LIMIT = 40 * 1024 * 1024
VIDEO_FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,flv,ogg"

router = APIRouter(prefix="/api/admin/v1/partners/media", tags=["partners-media"])


@asynccontextmanager
async def download_client(client=None):
    if client is not None:
        yield client
    else:
        context = ssl.create_default_context(cafile=os.environ.get("AWS_CA_BUNDLE"))
        async with httpx.AsyncClient(verify=context, trust_env=False, follow_redirects=False, timeout=5,
                                     limits=httpx.Limits(max_connections=4, max_keepalive_connections=4)) as owned:
            yield owned


async def download_video(settings, media: Media, target, *, client=None) -> None:
    started, status = time.perf_counter(), "success"
    try:
        await _download_video(settings, media, target, client=client)
    except BaseException:
        status = "error"
        raise
    finally:
        STORAGE_DOWNLOAD.labels(status).observe(time.perf_counter() - started)


async def _download_video(settings, media: Media, target, *, client=None) -> None:
    if not 0 < media.size_bytes <= settings.media_max_bytes:
        raise TelegramError("media_size_invalid")
    if not settings.s3_access_key_id or not settings.s3_secret_access_key:
        raise TelegramError("media_unconfigured", retry_after=30)
    url = (settings.s3_endpoint_url.rstrip("/") + "/" + quote(settings.s3_bucket_name, safe="")
           + "/" + quote(media.storage_key, safe="/"))
    request = AWSRequest(method="GET", url=url)
    S3SigV4Auth(Credentials(settings.s3_access_key_id, settings.s3_secret_access_key),
               "s3", settings.s3_region_name).add_auth(request)
    size, digest = 0, hashlib.sha256()
    try:
        async with asyncio.timeout(15), download_client(client) as client:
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


async def media_process(program: str, *args: str, timeout: int) -> tuple[int, bytes]:
    try:
        process = await asyncio.create_subprocess_exec(
            program, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        raise HTTPException(503, "Обработка видео временно недоступна") from None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    return process.returncode, stdout


async def video_info(path: str) -> tuple[dict, float, dict]:
    code, stdout = await media_process(
        "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
        "-format_whitelist", VIDEO_FORMATS, "-show_entries",
        "format=format_name,duration:format_tags=major_brand:stream=codec_type,codec_name,width,height,pix_fmt,sample_aspect_ratio:"
        "stream_disposition=attached_pic",
        "-of", "json", path, timeout=10)
    try:
        info = json.loads(stdout)
        videos = [stream for stream in info["streams"] if stream.get("codec_type") == "video"
                  and not stream.get("disposition", {}).get("attached_pic")]
        video = videos[0]
        duration = float(info["format"]["duration"])
        if (code or not isfinite(duration) or duration <= 0 or
                not 0 < video["width"] * video["height"] <= 4096 * 4096):
            raise ValueError
        return video, duration, info
    except (ValueError, TypeError, KeyError, IndexError):
        raise HTTPException(422, "Не удалось прочитать видео. Проверьте файл и попробуйте снова.") from None


def telegram_video(video: dict, duration: float, info: dict) -> bool:
    return ("mp4" in info["format"]["format_name"].split(",") and duration <= 60
            and len(info["streams"]) <= 2 and sum(s["codec_type"] == "video" for s in info["streams"]) == 1
            and video["width"] == video["height"] and video["codec_name"] == "h264")


async def validate_video(path: str) -> None:
    if not telegram_video(*await video_info(path)):
        raise HTTPException(422, "Нужен квадратный MP4/H.264 длительностью до 60 секунд")


def circle_crop(raw: str | None) -> dict | None:
    if raw is None:
        return None
    try:
        value = json.loads(raw) if len(raw) <= 128 else None
        if (not isinstance(value, dict) or set(value) != {"x", "y", "zoom"}
                or any(type(v) not in (int, float) or not isfinite(v) for v in value.values())
                or not 0 <= value["x"] <= 1 or not 0 <= value["y"] <= 1
                or not 1 <= value["zoom"] <= 4):
            raise ValueError
        return value
    except (ValueError, TypeError):
        raise HTTPException(422, "Выберите область видео заново: положение 0–100%, масштаб 1–4×") from None


async def normalize_circle(source, output, size: int, limit: int, crop: dict | None = None) -> tuple[bool, float, bool]:
    video, duration, info = await video_info(source)
    compatible = all(s["codec_type"] == "video" or (s["codec_type"], s["codec_name"]) == ("audio", "aac")
                     for s in info["streams"])
    brand = info["format"].get("tags", {}).get("major_brand", "").lower()
    if (crop is None and size <= limit and video["width"] <= 640 and compatible and video.get("pix_fmt") == "yuv420p"
            and (brand.startswith(("isom", "mp4", "iso")) or brand == "avc1")
            and telegram_video(video, duration, info)):
        return False, duration, False

    # Budget video and audio together for the full output, with room for the MP4 container.
    bitrate = min(3600, int(limit * 8 * .90 / min(duration, 60) / 1000) - 96)
    if bitrate <= 0:
        raise HTTPException(422, "Не удалось сжать видео до допустимого размера")
    audio = next((i for i, stream in enumerate(info["streams"]) if stream["codec_type"] == "audio"), None)
    # ffprobe returns streams in input order, including attached thumbnails.
    index = info["streams"].index(video)
    filters = ("crop='min(iw,ih)':'min(iw,ih)',"
               "scale='min(640,trunc(iw/2)*2)':-2,setsar=1,fps=30")
    if crop is not None:
        # Browser and encoder must agree on geometry; anamorphic input needs a dedicated preview first.
        if video.get("sample_aspect_ratio", "1:1") not in ("1:1", "0:1", "N/A"):
            raise HTTPException(422, "Для выбора области сохраните исходное видео с квадратными пикселями")
        filters = (f"crop='max(2,trunc(min(iw,ih)/{crop['zoom']}/2)*2)':ow:"
                   f"'trunc((iw-ow)*{crop['x']}/2)*2':'trunc((ih-oh)*{crop['y']}/2)*2',"
                   "scale='min(640,iw)':-2,setsar=1,fps=30")
    code, _ = await media_process(
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-protocol_whitelist", "file,pipe", "-format_whitelist", VIDEO_FORMATS, "-threads", "2", "-i", source,
        "-map", f"0:{index}", *(("-map", f"0:{audio}") if audio is not None else ()),
        "-t", "60", "-filter_threads", "1", "-vf", filters,
        "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "19",
        "-maxrate", f"{bitrate}k", "-bufsize", f"{bitrate}k",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-map_metadata", "-1",
        "-movflags", "+faststart", output, timeout=70)
    if code or not 0 < os.path.getsize(output) <= limit:
        raise HTTPException(422, "Не удалось подготовить кружок. Попробуйте файл меньшего размера.")
    processed = await video_info(output)
    if not telegram_video(*processed):
        raise HTTPException(422, "Не удалось подготовить видео в формате кружка")
    _, processed_duration, _ = processed
    return True, processed_duration, duration > 60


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
    if kind not in {"video", "photo", "circle"}:
        raise HTTPException(422, "Неизвестный тип файла")
    # Bound the complete multipart body before Starlette parses/spools it.
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > input_limit(settings, kind) + 65536:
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


def input_limit(settings, kind):
    if kind == "circle":
        return CIRCLES_INPUT_LIMIT
    return min(settings.media_max_bytes, 8 * 1024 * 1024) if kind == "photo" else settings.media_max_bytes


async def _upload(request, admin, session, settings, *, kind="video") -> dict:
    crop = circle_crop(request.query_params.get("crop"))
    if crop is not None and kind != "circle":
        raise HTTPException(422, "Выбор области доступен только для кружков")
    limit = input_limit(settings, kind)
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
        with ExitStack() as temporary:
            handle = temporary.enter_context(tempfile.NamedTemporaryFile(suffix=".input" if kind == "circle" else ".mp4"))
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
                if kind == "video":
                    await validate_video(handle.name)
                extension, mime = "mp4", "video/mp4"
            content_hash = digest.hexdigest()
            scope, body = f"admin:{admin.username}", {"sha256": content_hash}
            if kind != "video":
                body["kind"] = kind
            if crop is not None:
                body["crop"] = crop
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
                metadata = {}
                if kind == "circle":
                    output = temporary.enter_context(tempfile.NamedTemporaryFile(suffix=".mp4"))
                    args = (handle.name, output.name, size, settings.media_max_bytes)
                    converted, duration, trimmed = await normalize_circle(*args, **({"crop": crop} if crop else {}))
                    if converted:
                        handle = output
                        size = os.path.getsize(output.name)
                        content_hash = hashlib.file_digest(handle, "sha256").hexdigest()
                    metadata = {"duration_seconds": duration, "was_trimmed": trimmed}
                # A distinct digest keeps retries from overwriting an accepted object.
                media_id = str(uuid5(NAMESPACE_URL, json.dumps([scope, key], separators=(",", ":"))))
                storage_key = f"partners/catalog/{media_id}/{content_hash}.{extension}"
                async def operation() -> dict:
                    session.add(Media(id=media_id, storage_key=storage_key, size_bytes=size,
                                      content_type=mime, uploaded_by=admin.username, **metadata))
                    prefix = "/api/admin/v1/partners"
                    return {"id": media_id, "preview_url": f"{prefix}/media/{media_id}",
                            "size_bytes": size, "content_type": mime, **metadata}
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
            except (HTTPException, TimeoutError):
                raise
            except Exception:
                # The commit can be unknown: keep the object and replay the same key.
                raise HTTPException(503, "Не удалось сохранить файл. Повторите загрузку с тем же ключом") from None


@router.api_route("/{media_id}", methods=["GET", "HEAD"])
async def preview(media_id: str, admin: AdminDep, session: SessionDep, settings: SettingsDep, request: Request):
    row = await session.get(Media, media_id)
    if not row:
        raise HTTPException(404, "Файл не найден")
    storage_key, content_type, size = row.storage_key, row.content_type, row.size_bytes
    await session.close()
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
               "Content-Disposition": "inline", "Accept-Ranges": "bytes", "Content-Length": str(size)}
    if request.method == "HEAD":
        return Response(media_type=content_type, headers=headers)
    selected = None
    value = request.headers.get("range", "").strip()
    # Unsupported multi-ranges and unvalidated If-Range requests fall back to the full representation.
    if value.lower().startswith("bytes=") and "," not in value and not request.headers.get("if-range"):
        match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", value, re.IGNORECASE) if len(value) <= 128 else None
        if not match or not any(match.groups()):
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}",
                                                      "Content-Length": "0"})
        first, last = match.groups()
        start = int(first) if first else max(0, size - int(last))
        end = min(int(last), size - 1) if first and last else size - 1
        if start > end or start >= size or (not first and int(last) == 0):
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}",
                                                      "Content-Length": "0"})
        selected = f"bytes={start}-{end}"
        headers.update({"Content-Range": f"bytes {start}-{end}/{size}", "Content-Length": str(end - start + 1)})
    client = storage(settings)
    get_task = asyncio.create_task(asyncio.to_thread(client.get_object, Bucket=settings.s3_bucket_name,
        Key=storage_key, **({"Range": selected} if selected else {})))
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
    if selected and (result.get("ContentRange") != headers["Content-Range"]
                     or result.get("ContentLength") != int(headers["Content-Length"])):
        close()
        raise HTTPException(503, "Хранилище не подтвердило диапазон файла")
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
    return StreamingResponse(chunks(), media_type=content_type, status_code=206 if selected else 200,
        background=BackgroundTask(close), headers=headers)
