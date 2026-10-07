"""HTTP only reads bounded snapshots. Cache misses never trigger analytics SQL."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .models import DashboardSnapshot
from .queue_metrics import diagnostic_redis

BLOCKS = ("users", "usage", "finance", "advertising", "legacy", "reliability:24h", "reliability:7d")


def snapshot_key(product: str, days: int, block: str) -> str:
    return f"{product}:{days}:{block}" if not block.startswith("reliability:") else f"{product}:{block}"


async def read_dashboard(session: AsyncSession, product: str, days: int) -> dict[str, object]:
    names = BLOCKS if product == "hello" else ("users", "usage", "reliability:24h", "reliability:7d")
    keys = [snapshot_key(product, days, block) for block in names]
    result: dict[str, object] = {
        "product": product,
        "range_days": days,
        "timezone": "Europe/Minsk",
        "blocks": {},
    }
    redis = diagnostic_redis()
    rows: dict[str, dict[str, object]] = {}
    try:
        async with asyncio.timeout(0.3):
            values = await redis.mget(["welcome:dashboard:" + key for key in keys])
            for key, value in zip(keys, values, strict=True):
                if not value:
                    continue
                try:
                    row = json.loads(value)
                    cached_at = datetime.fromisoformat(row["collected_at"])
                    if isinstance(row["data"], dict) and cached_at.tzinfo is not None:
                        rows[key] = row
                except (ValueError, TypeError, KeyError):
                    continue
    except Exception:
        pass
    finally:
        try:
            await redis.aclose()
        except Exception:
            pass
    missing = [key for key in keys if key not in rows]
    if missing:
        try:
            async with asyncio.timeout(0.5):
                db_rows = (
                    await session.scalars(select(DashboardSnapshot).where(DashboardSnapshot.key.in_(missing)))
                ).all()
                rows.update(
                    {
                        row.key: {"data": row.payload, "collected_at": row.collected_at.isoformat()}
                        for row in db_rows
                    }
                )
        except (SQLAlchemyError, TimeoutError):
            await session.rollback()
    now = datetime.now(UTC)
    blocks: dict[str, object] = {}
    for block, key in zip(names, keys, strict=True):
        row = rows.get(key)
        at = datetime.fromisoformat(str(row["collected_at"])) if row else None
        blocks[block] = {
            "data": row["data"] if row else None,
            "collected_at": at.isoformat() if at else None,
            "stale": at is None or (now - at).total_seconds() > 600,
        }
    result["blocks"] = blocks
    legacy = rows.get(snapshot_key(product, days, "legacy"))
    if legacy:
        result = {**legacy["data"], **result}  # type: ignore[dict-item]
    result.setdefault("as_of", now.isoformat())
    return result
