"""Two-phase deletion prevents new references after the last reference check."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, text

from .db import independent_session
from .models import EditorMedia
from .storage import ObjectStorage

# Plan the operation reference set at its full cost. A direct EXISTS can favor
# a cheap first match and scan the entire history when the key is absent.
REFERENCE_SQL = """
WITH operation_reference AS MATERIALIZED (
    SELECT 1 FROM delivery_operation WHERE media @> CAST(:media AS jsonb)
)
SELECT EXISTS(SELECT 1 FROM content_attachment WHERE storage_key=:key)
    OR EXISTS(SELECT 1 FROM content_setup_media WHERE storage_key=:key)
    OR EXISTS(SELECT 1 FROM welcome_media WHERE storage_key=:key)
    OR EXISTS(SELECT 1 FROM welcome_draft_media WHERE storage_key=:key)
    OR EXISTS(SELECT 1 FROM broadcast WHERE content @> CAST(:broadcast AS jsonb))
    OR EXISTS(SELECT 1 FROM operation_reference)
    OR EXISTS(SELECT 1 FROM owner_control_state WHERE strpos(storage::text, :key)>0)
"""


async def unreferenced_keys(keys: list[str]) -> list[str]:
    safe = []
    async with asyncio.timeout(2.5), independent_session() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        for key in keys:
            if await session.scalar(select(EditorMedia.id).where(
                EditorMedia.descriptor["storage_key"].astext == key,
            ).limit(1)):
                continue
            reference = {"storage_key": key}
            if not await session.scalar(text(REFERENCE_SQL), {"key": key,
                "broadcast": json.dumps({"attachments": [reference]}), "media": json.dumps([reference]),
            }):
                safe.append(key)
    return safe


async def cleanup_media(storage: ObjectStorage, *, limit: int = 20, session_maker: Any = None) -> int:
    removed = 0
    maker = session_maker or independent_session
    cutoff = datetime.now(UTC) - timedelta(days=1)
    async with asyncio.timeout(2.5), maker() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        ids = list(await session.scalars(select(EditorMedia.id).where(EditorMedia.created_at < cutoff)
                                        .order_by(EditorMedia.cleanup_checked_at.asc().nullsfirst(), EditorMedia.created_at).limit(limit)))
    for media_id in ids:
        key = None
        async with asyncio.timeout(2.5), maker() as session, session.begin():
            await session.execute(text("SET LOCAL statement_timeout = '2s'"))
            await session.execute(text("SET LOCAL lock_timeout = '1s'"))
            asset = await session.scalar(select(EditorMedia).where(EditorMedia.id == media_id)
                                         .with_for_update(skip_locked=True))
            if asset is None:
                continue
            asset.cleanup_checked_at = datetime.now(UTC)
            key = asset.descriptor.get("storage_key")
            if not key:
                await session.delete(asset)
                removed += 1
                continue
            await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})
            reference = {"storage_key": key}
            if await session.scalar(text(REFERENCE_SQL), {"key": key,
                "broadcast": json.dumps({"attachments": [reference]}), "media": json.dumps([reference]),
            }):
                continue
            shared = await session.scalar(select(EditorMedia.id).where(
                EditorMedia.id != media_id, EditorMedia.descriptor["storage_key"].astext == key,
            ).limit(1))
            if shared is not None:
                await session.delete(asset)
                removed += 1
                continue
            asset.upload_status = "deleting"
        # Consumers require ready assets. Object I/O holds no database locks.
        async with asyncio.timeout(2.5):
            await storage.delete_many([key])
        async with asyncio.timeout(2.5), maker() as session, session.begin():
            await session.execute(text("SET LOCAL statement_timeout = '2s'"))
            await session.execute(text("SET LOCAL lock_timeout = '1s'"))
            await session.execute(delete(EditorMedia).where(EditorMedia.id == media_id,
                                                            EditorMedia.upload_status == "deleting"))
        removed += 1
    return removed
