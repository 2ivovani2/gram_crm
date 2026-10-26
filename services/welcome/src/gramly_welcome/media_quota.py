"""Short advisory-lock transactions serialize quota admission across API replicas."""
from __future__ import annotations

import asyncio
import uuid
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select, text, update

from .commercial import access_for_owner
from .db import independent_session
from .models import EditorMedia, Owner

UPLOADS_PER_OWNER = 2
upload_slots = asyncio.Semaphore(4)

# Include legacy Telegram uploads. Count one object once even when draft,
# published version and editor record refer to the same key.
OWNER_USAGE_SQL = """
SELECT coalesce(sum(size), 0) FROM (
  SELECT key, max(size) AS size FROM (
    SELECT descriptor->>'storage_key' AS key,
           greatest(0, coalesce((descriptor->>'size')::bigint, 0)) AS size
    FROM editor_media WHERE owner_id = :owner AND upload_status != 'uploading'
    UNION ALL
    SELECT m.storage_key, greatest(0, coalesce((m.descriptor->>'size')::bigint, 0))
    FROM content_setup_media m JOIN content_setup_request r ON r.id=m.request_id WHERE r.owner_id=:owner
    UNION ALL
    SELECT a.storage_key, greatest(a.size, 0)
    FROM content_attachment a JOIN content_step s ON s.id=a.step_id
    JOIN content_flow_version v ON v.id=s.version_id JOIN content_flow f ON f.id=v.flow_id
    JOIN managed_bot b ON b.id=f.bot_id WHERE b.owner_id=:owner
    UNION ALL
    SELECT m.storage_key, greatest(m.size, 0) FROM welcome_media m
    JOIN welcome_message_version v ON v.id=m.version_id JOIN managed_bot b ON b.id=v.bot_id
    WHERE b.owner_id=:owner
    UNION ALL
    SELECT m.storage_key, greatest(m.size, 0) FROM welcome_draft_media m
    JOIN welcome_draft d ON d.id=m.draft_id WHERE d.owner_id=:owner
  ) objects WHERE key IS NOT NULL GROUP BY key
) used
"""


async def reserve_upload(owner_id: int, size: int) -> uuid.UUID:
    media_id = uuid.uuid4()
    async with asyncio.timeout(2.5), independent_session() as session, session.begin():
        await session.execute(text("SET LOCAL lock_timeout = '1s'"))
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        # Owner actions already hold their Owner row; use a separate quota lock.
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended("
                                   "'welcome-media-quota:' || CAST(CAST(:owner AS bigint) AS text), 0))"), {"owner": owner_id})
        if await session.scalar(select(Owner.id).where(Owner.id == owner_id)) is None:
            raise HTTPException(404, "Владелец недоступен")
        active, reserved = (await session.execute(select(func.count(), func.coalesce(func.sum(EditorMedia.reserved_bytes), 0))
            .where(EditorMedia.owner_id == owner_id, EditorMedia.upload_status == "uploading"))).one()
        if active >= UPLOADS_PER_OWNER:
            raise HTTPException(429, "Дождитесь завершения текущих загрузок")
        access = await access_for_owner(session, owner_id)
        used = int(await session.scalar(text(OWNER_USAGE_SQL), {"owner": owner_id}) or 0)
        if size <= 0 or used + int(reserved) + size > access.media_storage_bytes:
            raise HTTPException(413, "Общий объём файлов превышает лимит тарифа")
        session.add(EditorMedia(id=media_id, owner_id=owner_id, descriptor={},
                                upload_status="uploading", reserved_bytes=size))
    return media_id


async def finish_upload(media_id: uuid.UUID, descriptor: dict[str, Any]) -> None:
    async with independent_session() as session, session.begin():
        asset = await session.get(EditorMedia, media_id, with_for_update=True)
        if asset is None or asset.upload_status != "uploading" or int(descriptor["size"]) > asset.reserved_bytes:
            raise RuntimeError("Upload exceeded or lost its quota reservation")
        asset.descriptor = descriptor
        asset.reserved_bytes = 0
        asset.upload_status = "ready"


async def release_upload(media_id: uuid.UUID) -> None:
    async with independent_session() as session, session.begin():
        asset = await session.get(EditorMedia, media_id, with_for_update=True)
        if asset is not None and asset.upload_status == "uploading":
            if asset.descriptor.get("storage_key"):
                asset.upload_status = "ready"
                asset.reserved_bytes = 0
            else:
                await session.delete(asset)


async def stage_upload(media_id: uuid.UUID, descriptor: dict[str, Any]) -> None:
    async with independent_session() as session, session.begin():
        asset = await session.get(EditorMedia, media_id, with_for_update=True)
        if asset is None or asset.upload_status != "uploading" or int(descriptor["size"]) > asset.reserved_bytes:
            raise HTTPException(413, "Файл превышает зарезервированный объём")
        asset.descriptor = descriptor


async def preserve_failed_upload(media_id: uuid.UUID, descriptor: dict[str, Any]) -> None:
    # A completed object with failed publication remains tracked for orphan cleanup.
    async with independent_session() as session, session.begin():
        await session.execute(update(EditorMedia).where(EditorMedia.id == media_id).values(
            descriptor=descriptor, upload_status="ready", reserved_bytes=0,
        ))
