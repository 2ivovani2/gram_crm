"""Atomic media replacement and cancellation, serialized with the existing clip receipt."""
import asyncio
import hashlib
import json
import os
import tempfile
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError

from .auth import AdminDep, MutationAdminDep, SessionDep, SettingsDep
from .circles_models import Clip
from .models import AdminAudit, IdempotencyRecord, Media
from .services import mutate

router = APIRouter()
CLEANUP_SCOPE = "circles:media-cleanup"


def valid_key(key):
    if not isinstance(key, str) or not 8 <= len(key) <= 128 or any(ord(c) < 32 for c in key):
        raise HTTPException(422, "Неверный ключ загрузки")
    return key


async def upload_lock(session, username, key):
    await session.execute(text("SET LOCAL lock_timeout='2s'"))
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                          {"key": f"admin:{username}:{valid_key(key)}"})


async def check_cancelled(session, username, key):
    if await session.get(IdempotencyRecord, (f"circles:cancel:{username}", valid_key(key))):
        raise HTTPException(409, "Загрузка отменена; новый кружок не создан")


async def record_cancelled_objects(sessions, username, save_key, media_id, keys):
    async with sessions() as session:
        await upload_lock(session, username, save_key)
        if await session.get(IdempotencyRecord, (f"circles:cancel:{username}", save_key)):
            item = await session.get(Media, media_id)
            if item:
                await discard_media(session, item)
            else:
                entry = await session.get(IdempotencyRecord, (CLEANUP_SCOPE, media_id))
                if entry:
                    entry.response = {"keys": sorted(set(entry.response["keys"]) | set(keys))}
                else:
                    session.add(IdempotencyRecord(scope=CLEANUP_SCOPE, key=media_id, request_hash="cleanup",
                                                  response={"keys": keys}))
            await session.commit()


async def discard_media(session, media):
    """Foreign keys protect committed catalogue records and immutable masters."""
    keys = []
    source_id = media.source_media_id
    for item in (media, await session.get(Media, source_id) if source_id else None):
        if item is None:
            continue
        try:
            async with session.begin_nested():
                await session.execute(delete(Media).where(Media.id == item.id))
            keys.append(item.storage_key)
        except IntegrityError:
            pass
    if keys:
        session.add(IdempotencyRecord(scope=CLEANUP_SCOPE, key=str(uuid4()), request_hash="cleanup",
                                      response={"keys": keys}))


async def cleanup_cancelled_media(sessions, settings):
    from .media import _drain_s3, storage
    async with sessions() as session:
        await session.execute(text("SET LOCAL statement_timeout='500ms'"))
        await session.execute(text("SET LOCAL lock_timeout='50ms'"))
        records = (await session.scalars(select(IdempotencyRecord).where(
            IdempotencyRecord.scope == CLEANUP_SCOPE).order_by(IdempotencyRecord.created_at).limit(2))).all()
        entries = [(r.key, r.response["keys"]) for r in records]
    if not entries:
        return
    client = storage(settings)
    try:
        for key, keys in entries:
            task = asyncio.create_task(asyncio.to_thread(client.delete_objects,
                Bucket=settings.s3_bucket_name, Delete={"Objects": [{"Key": k} for k in keys], "Quiet": True}))
            try:
                result = await asyncio.shield(task)
            except BaseException:
                await _drain_s3(task)
                raise
            if not result.get("Errors"):
                async with sessions() as session:
                    await session.execute(text("SET LOCAL lock_timeout='50ms'"))
                    await session.execute(delete(IdempotencyRecord).where(
                        IdempotencyRecord.scope == CLEANUP_SCOPE, IdempotencyRecord.key == key))
                    await session.commit()
    finally:
        client.close()


class CancelUpload(BaseModel):
    upload_key: str = Field(min_length=8, max_length=128)


@router.post("/circle-uploads/{save_key}/cancel")
async def cancel_upload(save_key: str, body: CancelUpload, request: Request, admin: MutationAdminDep,
                        session: SessionDep, settings: SettingsDep):
    valid_key(body.upload_key)
    await upload_lock(session, admin.username, save_key)
    saved = await session.get(IdempotencyRecord, (f"admin:{admin.username}", save_key))
    if saved and saved.response.get("id"):
        clip = await session.get(Clip, saved.response["id"])
        if clip:
            await session.commit()
            return {"status": "saved", "clip_id": clip.id}
    scope = f"circles:cancel:{admin.username}"
    if not await session.get(IdempotencyRecord, (scope, save_key)):
        session.add(IdempotencyRecord(scope=scope, key=save_key, request_hash="cancel",
                                      response={"cancelled": True}))
        session.add(AdminAudit(actor=admin.username, action="POST " + request.url.path,
                               resource="media", reason="Отмена незавершённой массовой загрузки"))
    media_id = str(uuid5(NAMESPACE_URL, json.dumps([f"admin:{admin.username}", body.upload_key], separators=(",", ":"))))
    item = await session.get(Media, media_id)
    if item:
        await discard_media(session, item)
    await session.commit()
    return {"status": "cancelled"}


async def framing_info(session, clip_id):
    clip = await session.get(Clip, clip_id)
    if not clip:
        raise HTTPException(404, "Кружок не найден")
    media = await session.get(Media, clip.media_id)
    source = await session.get(Media, media.source_media_id) if media.source_media_id else media
    return clip, media, source


def framing_response(media, source):
    return {"id": media.id, "preview_url": f"/api/admin/v1/partners/media/{media.id}",
            "source_url": f"/api/admin/v1/partners/media/{source.id}",
            "crop": (media.framing or {}).get("crop"),
            "legacy_source": (media.framing or {}).get("legacy_source", not bool(media.source_media_id)),
            "duration_seconds": media.duration_seconds, "size_bytes": media.size_bytes,
            "was_trimmed": media.was_trimmed}


@router.get("/circles/{clip_id}/framing")
async def get_framing(clip_id: int, admin: AdminDep, session: SessionDep):
    _, media, source = await framing_info(session, clip_id)
    return framing_response(media, source)


class Reframe(BaseModel):
    expected_media_id: str = Field(min_length=1, max_length=36)
    crop: dict


@router.put("/circles/{clip_id}/framing")
async def reframe(clip_id: int, body: Reframe, request: Request, admin: MutationAdminDep,
                  session: SessionDep, settings: SettingsDep):
    from .media import CIRCLES_INPUT_LIMIT, _drain_s3, circle_crop, download_video, normalize_circle, storage
    crop = circle_crop(json.dumps(body.crop))
    scope, key = f"admin:{admin.username}", valid_key(request.headers.get("Idempotency-Key", ""))
    values = body.model_dump()
    fingerprint = hashlib.sha256(json.dumps({"path": request.url.path, "body": values}, sort_keys=True,
                                           separators=(",", ":")).encode()).hexdigest()
    previous = await session.get(IdempotencyRecord, (scope, key))
    if previous:
        if previous.request_hash != fingerprint:
            raise HTTPException(409, "Ключ использован для другой области")
        if previous.response.get("conflict"):
            raise HTTPException(409, "Видео уже изменено. Откройте карточку заново")
        return previous.response
    _, old, source = await framing_info(session, clip_id)
    if old.id != body.expected_media_id:
        raise HTTPException(409, "Видео уже изменено. Откройте карточку заново")
    source_id = source.id
    legacy = (old.framing or {}).get("legacy_source", not bool(old.source_media_id))
    await session.close()
    slots = getattr(request.app.state, "partners_media_slots", None)
    if slots is None:
        slots = request.app.state.partners_media_slots = asyncio.Semaphore(settings.media_upload_concurrency)
    try:
        async with asyncio.timeout(120), slots:
            with tempfile.NamedTemporaryFile(suffix=".input") as original, tempfile.NamedTemporaryFile(suffix=".mp4") as output:
                await download_video(settings, source, original, max_bytes=CIRCLES_INPUT_LIMIT)
                original.flush()
                converted, duration, trimmed = await normalize_circle(original.name, output.name, source.size_bytes,
                                                                       settings.media_max_bytes, crop)
                handle = output if converted else original
                handle.seek(0)
                size = os.fstat(handle.fileno()).st_size
                handle.seek(0)
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
                new_id = str(uuid5(NAMESPACE_URL, json.dumps([scope, key], separators=(",", ":"))))
                storage_key = f"partners/catalog/{new_id}/{digest}.mp4"
                client = storage(settings)
                handle.seek(0)
                task = asyncio.create_task(asyncio.to_thread(client.upload_fileobj, handle,
                    settings.s3_bucket_name, storage_key, ExtraArgs={"ContentType": "video/mp4"}))
                try:
                    await asyncio.shield(task)
                except BaseException:
                    await _drain_s3(task)
                    raise
                finally:
                    client.close()
            async def operation():
                clip = await session.get(Clip, clip_id, with_for_update=True)
                if not clip or clip.media_id != body.expected_media_id:
                    # No catalogue entry can reference this unpublished version.
                    session.add(IdempotencyRecord(scope=CLEANUP_SCOPE, key=str(uuid4()), request_hash="cleanup",
                                                  response={"keys": [storage_key]}))
                    return {"conflict": True}
                media = Media(id=new_id, source_media_id=source_id, storage_key=storage_key, size_bytes=size,
                              content_type="video/mp4", uploaded_by=admin.username, duration_seconds=duration,
                              was_trimmed=trimmed, framing={"crop": crop, "legacy_source": legacy})
                session.add(media)
                await session.flush()
                clip.media_id = new_id
                return framing_response(media, source)
            result = await mutate(request, session, scope, values, operation, actor=admin.username, resource="circles-media")
            if result.get("conflict"):
                raise HTTPException(409, "Видео уже изменено. Откройте карточку заново")
            return result
    except TimeoutError:
        raise HTTPException(408, "Обработка заняла слишком долго. Повторите с тем же ключом") from None
