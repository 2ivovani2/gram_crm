"""Best-effort post-commit behavior events. No analytics I/O in the user transaction."""
import asyncio
import hashlib
import json
import logging
from collections import deque
from datetime import datetime, timedelta
from itertools import islice
from time import monotonic
from uuid import uuid4

from prometheus_client import Counter, Gauge
from sqlalchemy import delete, event, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .circles_analytics_models import AnalyticsEvent
from .maintenance import ReportSnapshot
from .models import utcnow

logger = logging.getLogger(__name__)
DROPPED = Counter("partners_circles_analytics_dropped_total", "Best effort behavior events omitted", ["reason"])
FLUSHED = Counter("partners_circles_analytics_flushed_total", "Behavior events persisted")
HEARTBEAT = Gauge("partners_circles_analytics_writer_seconds", "Latest successful behavior flush")
BUFFER = Gauge("partners_circles_analytics_buffer_events", "Bounded behavior buffer size")
BOOT = uuid4().hex
BOOT_AT = utcnow()
KINDS = frozenset({"new", "active", "view", "open", "trial", "trial_exhausted", "delivery", "like", "dislike",
                   "trial_policy", "conversion_v2", "trial_delivery", "trial_offer", "trial_cta", "trial_views_cta", "trial_like", "trial_dislike", "blocked",
                   "shop", "method", "support", "author", "empty", "random_confirm", "spin", "random_delivery", "task_open", "task_check", "task_complete", "task_error", "notice_click", "notice_optout", "promotion_open", "promotion_offer", "promotion_method"})
queue = deque()
size = 0
omitted = 0


def stage(session, user, kind, *, key=None, at=None, **data):
    if not session.info.get("circles_analytics_enabled") or kind not in KINDS:
        return
    data = {k: v for k, v in data.items() if k in {"clip_id", "author_id", "category", "method", "task_id", "campaign_recipient_id", "promotion_id"}}
    source = key or session.info.get("circles_analytics_source") or uuid4().hex
    row = {"id": hashlib.sha256(f"{source}:{kind}:{data}".encode()).hexdigest(),
           "at": at or utcnow(), "customer_id": user.id, "is_test": user.is_test, "kind": kind, "data": data}
    session.info.setdefault("circles_analytics_events", []).append(row)


@event.listens_for(Session, "after_commit")
def committed(session):
    global size, omitted
    if session.in_nested_transaction():
        return
    for row in session.info.pop("circles_analytics_events", []):
        weight = len(json.dumps(row, default=str).encode())
        if len(queue) >= 5000 or size + weight > 4 * 1024 * 1024:
            omitted += 1
            DROPPED.labels("buffer_full").inc()
            continue
        queue.append((row, weight))
        size += weight
    BUFFER.set(len(queue))


@event.listens_for(Session, "after_soft_rollback")
def rolled_back(session, previous):
    if previous.parent is None:
        session.info.pop("circles_analytics_events", None)


async def flush(sessions):
    global size, omitted
    batch = list(islice(queue, 500))
    async with sessions() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout='500ms'"))
        await session.execute(text("SET LOCAL lock_timeout='50ms'"))
        expired = select(AnalyticsEvent.id).where(AnalyticsEvent.at < utcnow() - timedelta(days=30),
            AnalyticsEvent.processed_at.is_not(None)).order_by(AnalyticsEvent.at, AnalyticsEvent.id).limit(500)
        await session.execute(delete(AnalyticsEvent).where(AnalyticsEvent.id.in_(expired)))
        # Estimated live tuples update without COUNT scans; two batches of overshoot are harmless.
        live_rows = await session.scalar(text("SELECT n_live_tup FROM pg_stat_user_tables WHERE relid='circles_analytics_event'::regclass"))
        limited = live_rows is None or live_rows >= 1_000_000
        if batch and not limited:
            await session.execute(insert(AnalyticsEvent).values([r for r, _ in batch]).on_conflict_do_nothing())
        if batch and limited:
            omitted += len(batch)
            DROPPED.labels("storage_limit").inc(len(batch))
        now = utcnow()
        row = await session.get(ReportSnapshot, "circles:writer:" + BOOT)
        payload = {"boot": BOOT, "dropped": omitted, "buffered": len(queue), "storage_limited": limited,
                   "started_at": BOOT_AT.isoformat(), "oldest": batch[0][0]["at"].isoformat() if batch else None}
        if row is None:
            session.add(ReportSnapshot(key="circles:writer:" + BOOT, parameters={}, payload=payload, collected_at=now))
        else:
            row.payload, row.collected_at = payload, now
    for _ in batch:
        _, weight = queue.popleft()
        size -= weight
    if not limited:
        FLUSHED.inc(len(batch))
    HEARTBEAT.set_to_current_time()
    BUFFER.set(len(queue))


async def writer(settings, stop, paused):
    if not settings.circles_analytics_enabled:
        return
    from .db import build_session_factory
    sessions = build_session_factory(settings.model_copy(update={"database_pool_size": 1}))
    retry_at = 0.0
    try:
        while not stop.is_set():
            if not paused() and monotonic() >= retry_at:
                try:
                    async with asyncio.timeout(1.5):
                        await flush(sessions)
                except Exception:
                    retry_at = monotonic() + 300
                    DROPPED.labels("writer_unavailable").inc()
                    logger.warning("circles_analytics_writer_unavailable")
            try:
                await asyncio.wait_for(stop.wait(), 10)
            except TimeoutError:
                pass
    finally:
        await sessions.kw["bind"].dispose()


async def snapshot(session, section, days, is_test):
    row = await session.scalar(select(ReportSnapshot).where(
        ReportSnapshot.key == f"circles:analytics:{int(is_test)}:{days}:{section}"))
    if row is None or row.payload is None or row.collected_at is None:
        return {"status": "unknown", "collected_at": None, "coverage": {"state": "unknown"}, "data": None}
    return {**row.payload, "collected_at": row.collected_at.isoformat(),
            "stale": (utcnow() - row.collected_at).total_seconds() > 1200}


def parse_time(value):
    return datetime.fromisoformat(value) if value else None
