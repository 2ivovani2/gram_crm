from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, exists, func, select, text, update

from .business_metrics import ensure_weekly_snapshot
from .config import get_settings
from .db import independent_session
from .media_cleanup import cleanup_media
from .models import (
    EventLog,
    IdempotencyRecord,
    InboxEvent,
    InboxSource,
    JoinRequestActivation,
    OwnerAction,
    OwnerReply,
    QueueStatus,
    TipSession,
    ViewChannelSnapshot,
    ViewCollectionRun,
    ViewMentionEvent,
    ViewPostObservation,
    WebSession,
)
from .storage import ObjectStorage

logger = logging.getLogger(__name__)
RETENTION_BATCH_SIZE = 1000
RETENTION_BATCHES = 5
OWNER_TERMINAL_STATUSES = ("delivered", "blocked", "failed", "superseded")


async def _transaction(statement: Any) -> int:
    # Every maintenance unit releases its locks before the next unit starts.
    async with asyncio.timeout(2.5), independent_session() as session, session.begin():
        await session.execute(text("SET LOCAL lock_timeout = '1s'"))
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        result = await session.execute(statement)
        return int(getattr(result, "rowcount", 0) or 0)


async def _batches(name: str, statement: Any) -> None:
    for _ in range(RETENTION_BATCHES):
        try:
            if await _transaction(statement) <= 0:
                break
        except Exception as exc:
            logger.warning("Maintenance unit failed name=%s class=%s", name, type(exc).__name__)
            break


def _ids(key: Any, *conditions: Any) -> Any:
    return select(key).where(*conditions).order_by(key).limit(RETENTION_BATCH_SIZE).with_for_update(skip_locked=True)


async def reconcile_inbox_sources() -> None:
    # Only the tiny scheduler is locked; commit this repair before retention or
    # partition DDL can touch large tables or encounter a blocked row.
    async with asyncio.timeout(2.5), independent_session() as session, session.begin():
        await session.execute(text("SET LOCAL lock_timeout = '1s'"))
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        await session.execute(select(InboxSource.source_key).with_for_update())
        await session.execute(text("""
            UPDATE inbox_source AS source
            SET pending_count = queue.pending_count,
                next_available_at = queue.next_available_at
            FROM (
              SELECT source.source_key, count(event.id) AS pending_count,
                     min(event.available_at) AS next_available_at
              FROM inbox_source AS source
              LEFT JOIN inbox_event AS event
                ON event.source_key = source.source_key
               AND event.status IN ('pending', 'retry')
              GROUP BY source.source_key
            ) AS queue
            WHERE queue.source_key = source.source_key
        """))


async def retain_owner_history(now: datetime) -> None:
    terminal = OwnerReply.status.in_(OWNER_TERMINAL_STATUSES)
    # Keep the dedupe receipt while removing sensitive terminal response bodies.
    # Pending/retry/sending/uncertain intents retain their recovery information.
    await _batches("owner_reply_payload", update(OwnerReply).where(
        OwnerReply.update_id.in_(_ids(
            OwnerReply.update_id, terminal, OwnerReply.payload != {},
            func.coalesce(OwnerReply.delivered_at, OwnerReply.created_at) < now - timedelta(days=30),
        )),
    ).values(payload={}))
    await _batches("owner_reply_receipts", delete(OwnerReply).where(
        OwnerReply.update_id.in_(_ids(
            OwnerReply.update_id, terminal,
            func.coalesce(OwnerReply.delivered_at, OwnerReply.created_at) < now - timedelta(days=180),
        )),
    ))
    await _batches("owner_action_receipts", delete(OwnerAction).where(
        OwnerAction.update_id.in_(_ids(
            OwnerAction.update_id, OwnerAction.completed_at < now - timedelta(days=180),
            ~exists(select(OwnerReply.update_id).where(OwnerReply.update_id == OwnerAction.update_id)),
        )),
    ))


async def maintain() -> None:
    settings = get_settings()
    now = datetime.now(UTC)
    try:
        await reconcile_inbox_sources()
    except Exception as exc:
        logger.warning("Inbox reconciliation failed class=%s", type(exc).__name__)

    for model, conditions in (
        (InboxEvent, (InboxEvent.status == QueueStatus.COMPLETED.value,
                      InboxEvent.received_at < now - timedelta(days=settings.raw_event_retention_days))),
        (InboxEvent, (InboxEvent.status == QueueStatus.DEAD.value,
                      InboxEvent.received_at < now - timedelta(days=settings.technical_retention_days))),
        (EventLog, (EventLog.created_at < now - timedelta(days=settings.technical_retention_days),)),
        (WebSession, (WebSession.expires_at < now,)),
        (IdempotencyRecord, (IdempotencyRecord.expires_at < now,)),
        (TipSession, (TipSession.expires_at < now,)),
        (ViewPostObservation, (ViewPostObservation.observed_at < now - timedelta(days=7),)),
        (ViewCollectionRun, (ViewCollectionRun.observed_at < now - timedelta(days=14),)),
        (ViewMentionEvent, (ViewMentionEvent.observed_at < now - timedelta(days=30),)),
        (ViewChannelSnapshot, (ViewChannelSnapshot.observed_at < now - timedelta(days=90),)),
    ):
        await _batches(model.__tablename__, delete(model).where(model.id.in_(_ids(model.id, *conditions))))
    await retain_owner_history(now)
    try:
        await cleanup_media(ObjectStorage(settings))
    except Exception as exc:
        logger.warning("Media cleanup failed class=%s", type(exc).__name__)
    await _batches("activation_expiry", update(JoinRequestActivation).where(
        JoinRequestActivation.id.in_(_ids(
            JoinRequestActivation.id,
            JoinRequestActivation.status.in_(("sent", "approved_without_activation")),
            JoinRequestActivation.expires_at < now,
        )),
    ).values(status="expired", error="activation_expired"))

    # DDL has its own bounded transaction and cannot retain inbox_source locks.
    try:
        await _transaction(text(PARTITION_MAINTENANCE_SQL))
    except Exception as exc:
        logger.warning("Delivery partition maintenance failed class=%s", type(exc).__name__)
    await _batches("delivery_archive", text(DELIVERY_ARCHIVE_SQL))
    try:
        async with asyncio.timeout(2.5), independent_session() as session:
            await session.execute(text("SET LOCAL lock_timeout = '1s'"))
            await session.execute(text("SET LOCAL statement_timeout = '2s'"))
            await ensure_weekly_snapshot(session, now=now)
    except Exception as exc:
        logger.warning("Weekly snapshot failed class=%s", type(exc).__name__)


PARTITION_MAINTENANCE_SQL = """
DO $$
DECLARE previous_month date := (date_trunc('month', now()) - interval '1 month')::date;
DECLARE start_month date := date_trunc('month', now())::date;
DECLARE next_month date := (start_month + interval '1 month')::date;
DECLARE after_next date := (start_month + interval '2 months')::date;
DECLARE expired_partition text :=
  'delivery_job_history_' || to_char(start_month - interval '7 months', 'YYYYMM');
BEGIN
  EXECUTE format(
    'CREATE TABLE IF NOT EXISTS %I PARTITION OF delivery_job_history '
    'FOR VALUES FROM (%L) TO (%L)',
    'delivery_job_history_' || to_char(previous_month, 'YYYYMM'),
    previous_month, start_month
  );
  EXECUTE format(
    'CREATE TABLE IF NOT EXISTS %I PARTITION OF delivery_job_history '
    'FOR VALUES FROM (%L) TO (%L)',
    'delivery_job_history_' || to_char(start_month, 'YYYYMM'),
    start_month, next_month
  );
  EXECUTE format(
    'CREATE TABLE IF NOT EXISTS %I PARTITION OF delivery_job_history '
    'FOR VALUES FROM (%L) TO (%L)',
    'delivery_job_history_' || to_char(next_month, 'YYYYMM'),
    next_month, after_next
  );
  EXECUTE format('DROP TABLE IF EXISTS %I', expired_partition);
END $$
"""
DELIVERY_ARCHIVE_SQL = """
WITH archived AS (
  DELETE FROM delivery_job
  WHERE id IN (
    SELECT id FROM delivery_job
    WHERE status IN ('completed','failed','cancelled')
      AND updated_at < now() - interval '7 days'
    ORDER BY id
    LIMIT 1000
    FOR UPDATE SKIP LOCKED
  )
  RETURNING *
)
INSERT INTO delivery_job_history
  (id, source_kind, source_id, bot_id, lane, status, due_at,
   deadline_at, attempts, error_code, created_at, finished_at)
SELECT id, source_kind, source_id, bot_id, lane, status, due_at,
       deadline_at, attempts, error_code, created_at, updated_at
FROM archived
ON CONFLICT DO NOTHING
"""


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(maintain())


if __name__ == "__main__":
    run()
