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
from .media_framing import router as framing_router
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


async def download_video(settings, media: Media, target, *, client=None, max_bytes=None) -> None:
    started, status = time.perf_counter(), "success"
    try:
        await _download_video(settings, media, target, client=client, max_bytes=max_bytes)
    except BaseException:
        status = "error"
        raise
    finally:
        STORAGE_DOWNLOAD.labels(status).observe(time.perf_counter() - started)


async def _download_video(settings, media: Media, target, *, client=None, max_bytes=None) -> None:
    if not 0 < media.size_bytes <= (max_bytes or settings.media_max_bytes):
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


async def watch_disconnect(request, parent):
    while True:
        await asyncio.sleep(.25)
        if await request.is_disconnected():
            parent.cancel()
            return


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
        "stream_disposition=attached_pic:stream_side_data=rotation",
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
        value = json.loads(raw) if len(raw) <= 512 else None
        if (not isinstance(value, dict) or not {"x", "y", "zoom"} <= value.keys()
                or value.keys() - {"x", "y", "zoom", "mode", "rotation", "bounds"}
                or any(type(value[k]) not in (int, float) or not isfinite(value[k]) for k in ("x", "y", "zoom"))
                or not 0 <= value["x"] <= 1 or not 0 <= value["y"] <= 1 or not 1 <= value["zoom"] <= 4
                or type(value.get("rotation", 0)) is not int or value.get("rotation", 0) not in (0, 90, 180, 270)
                or value.get("mode", "manual") not in ("auto", "manual")):
            raise ValueError
        if "bounds" in value:
            b = value["bounds"]
            if (not isinstance(b, dict) or set(b) != {"x", "y", "width", "height"}
                    or any(type(v) not in (int, float) or not isfinite(v) for v in b.values())
                    or min(b["x"], b["y"]) < 0 or min(b["width"], b["height"]) <= 0
                    or b["x"] + b["width"] > 1.00001 or b["y"] + b["height"] > 1.00001):
                raise ValueError
        return value
    except (ValueError, TypeError):
        raise HTTPException(422, "Выберите область видео заново: положение 0–100%, масштаб 1–4×") from None


async def content_bounds(source: str) -> dict | None:
    # Six sampled frames, conservative union: dark scenes must not turn into tiny crops.
    code, data = await media_process("ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
        "-format_whitelist", VIDEO_FORMATS, "-threads", "2", "-i", source, "-t", "3", "-an",
        "-filter_threads", "1", "-vf", "fps=2,cropdetect=limit=0.0941176:round=2:skip=0,metadata=mode=print:file=-",
        "-frames:v", "6", "-f", "null", "-", timeout=10)
    frames = []
    for block in data.decode("utf-8", "replace").split("frame:")[1:]:
        values = {k: int(v) for k, v in re.findall(r"lavfi.cropdetect.(x1|x2|y1|y2)=(\d+)", block)}
        if len(values) == 4 and values["x2"] > values["x1"] and values["y2"] > values["y1"]:
            frames.append(values)
    if code or len(frames) < 3:
        return None
    video, _, _ = await video_info(source)
    w, h = video["width"], video["height"]
    if any(abs(v.get("rotation", 0)) % 180 == 90 for v in video.get("side_data_list", [])):
        w, h = h, w
    x, y = min(v["x1"] for v in frames), min(v["y1"] for v in frames)
    right, bottom = max(v["x2"] for v in frames)+1, max(v["y2"] for v in frames)+1
    if not (0 <= x < right <= w and 0 <= y < bottom <= h) or (right-x)*(bottom-y) < w*h*.2:
        return None
    return {"x": x/w, "y": y/h, "width": (right-x)/w, "height": (bottom-y)/h}


def crop_filter(crop: dict | None) -> str:
    c = crop or {"mode": "auto", "rotation": 0}
    rotation = c.get("rotation", 0)
    filters = {0: [], 90: ["transpose=clock"], 180: ["hflip", "vflip"], 270: ["transpose=cclock"]}[rotation].copy()
    b = c.get("bounds")
    if b:
        x, y, w, h = (b[k] for k in ("x", "y", "width", "height"))
        for _ in range(rotation // 90):
            x, y, w, h = 1-y-h, x, h, w
        filters.append(f"crop='max(2,trunc(iw*{w}/2)*2)':'max(2,trunc(ih*{h}/2)*2)':"
                       f"'trunc(iw*{x}/2)*2':'trunc(ih*{y}/2)*2'")
    if c.get("mode") == "auto":
        filters.append("crop='min(iw,ih)':'min(iw,ih)':(iw-ow)/2:'min(ih-oh,(ih-oh)/2+ih*0.05)'")
    else:
        filters.append(f"crop='max(2,trunc(min(iw,ih)/{c['zoom']}/2)*2)':ow:"
                       f"'trunc((iw-ow)*{c['x']}/2)*2':'trunc((ih-oh)*{c['y']}/2)*2'")
    return ",".join([*filters, "scale='min(640,iw)':-2", "setsar=1", "fps=30"])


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
    if crop is not None and video.get("sample_aspect_ratio", "1:1") not in ("1:1", "0:1", "N/A"):
        raise HTTPException(422, "Для выбора области сохраните исходное видео с квадратными пикселями")
    filters = crop_filter(crop)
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
            original, original_size, original_hash = handle, size, content_hash
            scope, body = f"admin:{admin.username}", {"sha256": content_hash}
            if kind != "video":
                body["kind"] = kind
            if crop is not None:
                body["crop"] = crop
            save_key = request.headers.get("X-Circles-Save-Key")
            if save_key:
                from .media_framing import check_cancelled, upload_lock
                await check_cancelled(session, admin.username, save_key)
                await session.close()
            key = request.headers.get("Idempotency-Key", "")
            if not 8 <= len(key) <= 128 or any(ord(c) < 32 for c in key):
                raise HTTPException(422, "Требуется Idempotency-Key длиной 8–128 символов")
            fingerprint = hashlib.sha256(json.dumps({"path": request.url.path, "body": body}, sort_keys=True,
                                                    separators=(",", ":")).encode()).hexdigest()
            disconnect = None
            object_keys = []
            try:
                previous = await session.get(IdempotencyRecord, (scope, key))
                receipt = (previous.request_hash, previous.response or {}) if previous else None
                await session.close()
                if receipt:
                    if receipt[0] != fingerprint:
                        raise HTTPException(409, "Этот ключ уже использован для другого действия")
                    return receipt[1]
                disconnect = asyncio.create_task(watch_disconnect(request, asyncio.current_task()))
                metadata = {}
                if kind == "circle":
                    if crop is None or (crop.get("mode") == "auto" and "bounds" not in crop):
                        bounds = await content_bounds(handle.name)
                        crop = {**(crop or {"x": .5, "y": .5, "zoom": 1, "mode": "auto", "rotation": 0}),
                                **({"bounds": bounds} if bounds else {})}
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
                    if save_key:
                        await upload_lock(session, admin.username, save_key)
                        try:
                            await check_cancelled(session, admin.username, save_key)
                        except HTTPException:
                            from .media_framing import CLEANUP_SCOPE
                            session.add(IdempotencyRecord(scope=CLEANUP_SCOPE, key=media_id, request_hash="cleanup",
                                response={"keys": [storage_key, source_key] if source_id else [storage_key]}))
                            return {"cancelled": True}
                    if source_id:
                        session.add(Media(id=source_id, storage_key=source_key, size_bytes=original_size,
                                          content_type="video/mp4", uploaded_by=admin.username))
                        await session.flush()
                    session.add(Media(id=media_id, source_media_id=source_id,
                                      framing={"crop": crop or {"x": .5, "y": .5, "zoom": 1, "mode": "auto", "rotation": 0},
                                               "legacy_source": False} if source_id else None,
                                      storage_key=storage_key, size_bytes=size,
                                      content_type=mime, uploaded_by=admin.username, **metadata))
                    prefix = "/api/admin/v1/partners"
                    return {"id": media_id, "preview_url": f"{prefix}/media/{media_id}",
                            "size_bytes": size, "content_type": mime, **metadata}
                source_id = str(uuid5(NAMESPACE_URL, json.dumps([scope, key, "source"], separators=(",", ":")))) if kind == "circle" else None
                source_key = f"partners/catalog/{source_id}/{original_hash}.mp4"
                object_keys = [storage_key, source_key] if source_id else [storage_key]
                client = storage(settings)
                handle.seek(0)
                upload_task = asyncio.create_task(asyncio.to_thread(
                    client.upload_fileobj, handle, settings.s3_bucket_name, storage_key,
                    ExtraArgs={"ContentType": mime}))
                try:
                    await asyncio.shield(upload_task)
                    if source_id:
                        original.seek(0)
                        upload_task = asyncio.create_task(asyncio.to_thread(client.upload_fileobj, original,
                            settings.s3_bucket_name, source_key, ExtraArgs={"ContentType": "video/mp4"}))
                        await asyncio.shield(upload_task)
                except BaseException:
                    await _drain_s3(upload_task)
                    raise
                finally:
                    client.close()
                result = await mutate(request, session, scope, body, operation,
                                      actor=admin.username, resource="media")
                if result.get("cancelled"):
                    raise HTTPException(409, "Загрузка отменена; новый кружок не создан")
                return result
            except BaseException as error:
                if save_key and object_keys:
                    from .media_framing import record_cancelled_objects
                    with CancelScope(shield=True):
                        try:
                            await record_cancelled_objects(request.app.state.sessions, admin.username,
                                                           save_key, media_id, object_keys)
                        except Exception:
                            pass  # Unknown commits retain their objects for replay; never delete speculatively.
                if isinstance(error, (HTTPException, TimeoutError)) or not isinstance(error, Exception):
                    raise
                raise HTTPException(503, "Не удалось сохранить файл. Повторите загрузку с тем же ключом") from None
            finally:
                if disconnect:
                    disconnect.cancel()
                    with CancelScope(shield=True):
                        await asyncio.gather(disconnect, return_exceptions=True)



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


router.include_router(framing_router)
