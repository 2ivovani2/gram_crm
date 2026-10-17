"""Isolated consumer for GramlyView's potentially long MTProto scans.

The worker continuously fills its bounded slots. Updates from one person remain ordered, while
different people can be served concurrently without occupying Hello workers.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from prometheus_client import start_http_server
from sqlalchemy import func, select, text

from ..config import get_settings
from ..db import independent_session, session_factory
from ..metrics import (
    QUEUE_METRICS_UPDATED,
    RESPONSE_STAGE_DURATION,
    VIEW_COLLECTION_FAILURES,
    VIEW_LAST_SUCCESS_AGE,
    VIEW_QUEUE_AGE,
    VIEW_QUEUE_DEPTH,
    WORKER_ACTIVE,
)
from ..models import InboxEvent, InboxSource, ViewCollectionRun
from ..repository import claim_inbox_batch, retry_inbox_event
from .events import process_claimed_event
from .health import WorkerHealth
from .leased import run_leased

logger = logging.getLogger(__name__)
VIEW_CONCURRENCY = 4
VIEW_TIMEOUT_SECONDS = 900


async def refresh_view_metrics() -> None:
    now = datetime.now(UTC)
    async with asyncio.timeout(2.5), independent_session() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        pending, due_at = (
            await session.execute(
                select(InboxSource.pending_count, InboxSource.next_available_at).where(
                    InboxSource.source_key == "view"
                )
            )
        ).one_or_none() or (0, None)
        expired, expired_at = (
            await session.execute(
                select(func.count(InboxEvent.id), func.min(InboxEvent.available_at)).where(
                    InboxEvent.source_key == "view",
                    InboxEvent.status == "processing",
                    InboxEvent.lease_expires_at <= now,
                )
            )
        ).one()
        failures = await session.scalar(
            select(func.count(ViewCollectionRun.id)).where(
                ViewCollectionRun.observed_at >= now - timedelta(hours=1),
                ViewCollectionRun.error_code != "",
            )
        )
        last_success = await session.scalar(
            select(ViewCollectionRun.observed_at)
            .where(ViewCollectionRun.error_code == "")
            .order_by(ViewCollectionRun.observed_at.desc())
            .limit(1)
        )
    oldest_due = min(
        (value for value in (due_at if pending else None, expired_at) if value is not None and value <= now),
        default=None,
    )
    QUEUE_METRICS_UPDATED.labels("view").set_to_current_time()
    VIEW_QUEUE_DEPTH.set(int(pending or 0) + int(expired or 0))
    VIEW_QUEUE_AGE.set((now - oldest_due).total_seconds() if oldest_due is not None else 0)
    VIEW_COLLECTION_FAILURES.set(int(failures or 0))
    VIEW_LAST_SUCCESS_AGE.set((now - last_success).total_seconds() if last_success is not None else 0)


async def process_view_batch(events: list[InboxEvent], worker_id: str, max_attempts: int) -> None:
    by_actor: dict[int, list[InboxEvent]] = defaultdict(list)
    for event in events:
        by_actor[event.actor_id if event.actor_id is not None else -event.id].append(event)

    async def process_actor(actor_events: list[InboxEvent]) -> None:
        for event in sorted(actor_events, key=lambda item: item.update_id):
            try:
                RESPONSE_STAGE_DURATION.labels("view", "queue").observe(
                    max(0, (datetime.now(UTC) - event.received_at).total_seconds())
                )
                await run_leased(
                    process_claimed_event(event, worker_id, max_attempts),
                    InboxEvent,
                    event.id,
                    worker_id,
                    timeout_seconds=VIEW_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                logger.warning("View lease failed event_id=%s class=%s", event.id, type(exc).__name__)
                async with session_factory() as session:
                    await retry_inbox_event(session, event, worker_id, type(exc).__name__, max_attempts)
                break

    await asyncio.gather(*(process_actor(actor_events) for actor_events in by_actor.values()))


async def consume_view_queue(
    worker_id: str, max_attempts: int, stopping: asyncio.Event, poll_seconds: float,
    health: WorkerHealth,
) -> None:
    active: set[asyncio.Task[None]] = set()
    try:
        while not stopping.is_set():
            try:
                if len(active) < VIEW_CONCURRENCY:
                    async with session_factory() as session:
                        events = await claim_inbox_batch(
                            session, worker_id=worker_id, limit=VIEW_CONCURRENCY - len(active),
                            lease_seconds=180, only_view=True,
                        )
                    for event in events:
                        active.add(asyncio.create_task(process_view_batch([event], worker_id, max_attempts)))
                health.mark("view", healthy=True)
                if active:
                    done, active = await asyncio.wait(
                        active, timeout=poll_seconds, return_when=asyncio.FIRST_COMPLETED,
                    )
                    await asyncio.gather(*done)
                else:
                    try:
                        await asyncio.wait_for(stopping.wait(), timeout=poll_seconds)
                    except TimeoutError:
                        pass
            except Exception as exc:
                health.mark("view", healthy=False)
                logger.warning("View queue dependency/retry class=%s", type(exc).__name__)
                await asyncio.sleep(2)
    finally:
        await asyncio.gather(*active, return_exceptions=True)


async def serve() -> None:
    settings = get_settings()
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stopping.set)
    worker_id = f"view:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    health = WorkerHealth({"view": 90})
    server = health.start()
    WORKER_ACTIVE.labels("view").inc()

    async def heartbeat() -> None:
        while not stopping.is_set():
            health.mark("view")
            try:
                await asyncio.wait_for(stopping.wait(), timeout=15)
            except TimeoutError:
                pass

    heartbeat_task = asyncio.create_task(heartbeat())
    async def metrics_loop() -> None:
        QUEUE_METRICS_UPDATED.labels("view")
        while not stopping.is_set():
            try:
                await refresh_view_metrics()
            except Exception as exc:
                logger.warning("View metrics unavailable class=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(stopping.wait(), timeout=30)
            except TimeoutError:
                pass

    metrics_task = asyncio.create_task(metrics_loop())
    try:
        await consume_view_queue(worker_id, settings.max_attempts, stopping, settings.worker_poll_seconds, health)
    finally:
        heartbeat_task.cancel()
        metrics_task.cancel()
        await asyncio.gather(heartbeat_task, metrics_task, return_exceptions=True)
        WORKER_ACTIVE.labels("view").dec()
        server.shutdown()


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    start_http_server(9090)
    asyncio.run(serve())
