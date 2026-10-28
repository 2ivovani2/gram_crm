"""Best-effort diagnostics never participate in consuming an inbox event."""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any, cast

from redis.asyncio import Redis
from sqlalchemy import func, select, text

from .config import get_settings
from .db import independent_session
from .metrics import OLDEST_PENDING_AGE, QUEUE_DEPTH, QUEUE_METRICS_UPDATED
from .models import (
    DeliveryOperation,
    InboxEvent,
    JoinRequestActivation,
    OwnerNotification,
    RotationRecommendation,
)
from .repository import queue_snapshot

logger = logging.getLogger(__name__)
CACHE = "welcome:queue:terminal:v1"
LOCK = CACHE + ":lock"


def diagnostic_redis(*, connect_timeout: float = 0.2) -> Redis:
    return cast(Redis, Redis.from_url(get_settings().valkey_url, socket_timeout=0.2, socket_connect_timeout=connect_timeout))


async def sample_active() -> None:
    async with asyncio.timeout(2.5), independent_session() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        snapshot = await queue_snapshot(session, include_owner=not get_settings().separate_owner_worker)
    # Publish only a complete sample. Partial queries cannot reset gauges.
    for queue, (depth, _dead, age) in snapshot.items():
        QUEUE_DEPTH.labels(queue, "actionable").set(depth)
        OLDEST_PENDING_AGE.labels(queue).set(age)
    QUEUE_METRICS_UPDATED.labels("active").set_to_current_time()


async def sample_terminal(redis: Any) -> None:
    cached = await redis.get(CACHE)
    if cached:
        data = json.loads(cached)
        for queue, count in data["counts"].items():
            QUEUE_DEPTH.labels(queue, "dead").set(count)
        QUEUE_METRICS_UPDATED.labels("terminal").set(data["at"])
        if time.time() - data["at"] < 300:
            return
    token = uuid.uuid4().hex
    if not await redis.set(LOCK, token, nx=True, ex=30):
        return
    try:
        counts = {}
        for name, model, status in (
            ("events", InboxEvent, "dead"),
            ("content_operations", DeliveryOperation, "failed"),
            ("join_activations", JoinRequestActivation, "failed"),
            ("rotation", RotationRecommendation, "failed"),
            ("owner_notifications", OwnerNotification, "failed"),
        ):
            started = time.monotonic()
            try:
                # Each independent measurement keeps its own transaction budget.
                async with asyncio.timeout(2.5), independent_session() as session, session.begin():
                    await session.execute(text("SET LOCAL statement_timeout = '2s'"))
                    query = select(func.count()).select_from(model).where(model.status == status)
                    if model is InboxEvent:
                        query = query.where(InboxEvent.source_key != "view")
                    counts[name] = int(await session.scalar(query) or 0)
            except Exception as exc:
                logger.warning("Terminal diagnostics unavailable stage=%s duration_ms=%d class=%s",
                               name, int((time.monotonic() - started) * 1000), type(exc).__name__)
                raise
        data = {"at": time.time(), "counts": counts}
        await redis.set(CACHE, json.dumps(data), ex=86400)
        for queue, count in counts.items():
            QUEUE_DEPTH.labels(queue, "dead").set(count)
        QUEUE_METRICS_UPDATED.labels("terminal").set(data["at"])
    except Exception:
        # Retry a failed refresh after 30s; a five-minute lock can keep diagnostics stale.
        raise
    else:
        await redis.eval("if redis.call('GET',KEYS[1]) == ARGV[1] then return redis.call('DEL',KEYS[1]) end", 1, LOCK, token)


async def metrics_loop(stopping: asyncio.Event) -> None:
    redis = diagnostic_redis()
    # Unknown/cold diagnostics are stale too; absent series would evade the alert.
    for kind in ("active", "terminal"):
        QUEUE_METRICS_UPDATED.labels(kind)
    try:
        while not stopping.is_set():
            for sample in (sample_active, lambda: sample_terminal(redis)):
                try:
                    # Samplers bound their queries; a second deadline can cancel
                    # asyncpg's connection cleanup while handling the first one.
                    await sample()
                except Exception as exc:
                    logger.warning("Queue diagnostics unavailable class=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(stopping.wait(), timeout=10)
            except TimeoutError:
                pass
    finally:
        await redis.aclose()
