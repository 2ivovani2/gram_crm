from __future__ import annotations

import argparse
import asyncio
import logging
import math
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any

import httpx
from sqlalchemy import delete, event, exists, func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from .business_metrics import ensure_weekly_snapshot
from .config import get_settings
from .db import build_engine, independent_session
from .models import (
    EventLog,
    FeatureFlag,
    FlowReceipt,
    IdempotencyRecord,
    InboxEvent,
    InboxReceipt,
    InboxSource,
    JobReceipt,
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
from .retention_cleanup import HISTORY_DAYS

logger = logging.getLogger(__name__)
RETENTION_BATCH_SIZE = 1000
RETENTION_BATCHES = 5
RUN_SECONDS = 45
_sessions: ContextVar[Any] = ContextVar("maintenance_sessions", default=None)


def sessions() -> Any:
    return (_sessions.get() or independent_session)()


OWNER_TERMINAL_STATUSES = ("delivered", "blocked", "failed", "superseded")


async def _transaction(statement: Any) -> int:
    # Every maintenance unit releases its locks before the next unit starts.
    async with asyncio.timeout(2.5), sessions() as session, session.begin():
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
    return (
        select(key)
        .where(*conditions)
        .order_by(key)
        .limit(RETENTION_BATCH_SIZE)
        .with_for_update(skip_locked=True)
    )


async def reconcile_inbox_sources() -> None:
    # Only the tiny scheduler is locked; commit this repair before retention or
    # partition DDL can touch large tables or encounter a blocked row.
    async with asyncio.timeout(2.5), sessions() as session, session.begin():
        await session.execute(text("SET LOCAL lock_timeout = '1s'"))
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        await session.execute(select(InboxSource.source_key).with_for_update())
        await session.execute(
            text("""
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
        """)
        )


async def retain_owner_history(now: datetime) -> None:
    terminal = OwnerReply.status.in_(OWNER_TERMINAL_STATUSES)
    # Keep the dedupe receipt while removing sensitive terminal response bodies.
    # Pending/retry/sending/uncertain intents retain their recovery information.
    await _batches(
        "owner_reply_payload",
        update(OwnerReply)
        .where(
            OwnerReply.update_id.in_(
                _ids(
                    OwnerReply.update_id,
                    terminal,
                    OwnerReply.payload != {},
                    func.coalesce(OwnerReply.completed_at, OwnerReply.delivered_at) < now - timedelta(days=HISTORY_DAYS),
                )
            ),
        )
        .values(payload={}),
    )
    await _batches(
        "owner_reply_receipts",
        delete(OwnerReply).where(
            OwnerReply.update_id.in_(
                _ids(
                    OwnerReply.update_id,
                    terminal,
                    func.coalesce(OwnerReply.completed_at, OwnerReply.delivered_at) < now - timedelta(days=180),
                )
            ),
        ),
    )
    await _batches(
        "owner_action_receipts",
        delete(OwnerAction).where(
            OwnerAction.update_id.in_(
                _ids(
                    OwnerAction.update_id,
                    OwnerAction.completed_at < now - timedelta(days=180),
                    ~exists(
                        select(OwnerReply.update_id).where(OwnerReply.update_id == OwnerAction.update_id)
                    ),
                )
            ),
        ),
    )


GUARD_SQL = """
SELECT
 EXISTS(SELECT 1 FROM inbox_event WHERE status='processing' AND lease_expires_at<now())
 OR EXISTS(SELECT 1 FROM delivery_operation WHERE status='processing' AND lease_expires_at<now())
 OR EXISTS(SELECT 1 FROM owner_reply WHERE status='sending' AND lease_expires_at<now())
 OR coalesce((SELECT min(lease_expires_at)<now() FROM delivery_job WHERE status='processing'),false)
 OR EXISTS(SELECT 1 FROM greeting_delivery WHERE status='processing' AND lease_expires_at<now())
 OR EXISTS(SELECT 1 FROM join_request WHERE status='processing' AND lease_expires_at<now())
 OR EXISTS(SELECT 1 FROM join_request_activation WHERE status='processing' AND lease_expires_at<now())
 OR EXISTS(SELECT 1 FROM client_message WHERE status='processing' AND lease_expires_at<now()) AS expired_leases
"""


def healthy_measurements(values: dict[str, float | None]) -> bool:
    # No-traffic latency is absent, not zero. Fresh diagnostics and queues still
    # have to demonstrate that cleanup will not compete with delayed work.
    required = {
        "queue_age",
        "replication_streaming",
        "replication_lag_seconds",
        "replication_lag_bytes",
        "replication_metrics_age",
        *("diagnostics_age_" + kind for kind in ("active", "delivery", "terminal", "view")),
    }
    for name in required:
        value = values.get(name)
        if value is None or not math.isfinite(value):
            return False
    thresholds = {
        "owner_p95": 5,
        "greeting_p95": 5,
        "greeting_p99": 15,
        "webhook_p99": 0.25,
        **{"diagnostics_age_" + kind: 600 for kind in ("active", "delivery", "terminal", "view")},
        "queue_age": 5,
        "replication_lag_seconds": 5,
        "replication_lag_bytes": 16 * 1024 * 1024,
        "replication_metrics_age": 60,
    }
    return (
        values["replication_streaming"] is not None
        and values["replication_streaming"] >= 1
        and all(
            value is None or 0 <= value <= thresholds[name]
            for name, value in values.items()
            if name in thresholds
        )
    )


def replication_metrics_age_query(cluster: str) -> str:
    ages = " or ".join(
        f'label_replace(time()-timestamp({metric}{{{cluster}}}), "cnpg_measurement", "{metric}", "", "")'
        for metric in (
            "cnpg_pg_replication_streaming_replicas",
            "cnpg_pg_stat_replication_replay_lag_seconds",
            "cnpg_pg_stat_replication_replay_diff_bytes",
        )
    )
    return f"max({ages})"


async def cleanup_safe(session: Any) -> bool:
    from .dashboard_collect import PROM, PROMETHEUS

    selected = {
        name: PROM["hello"][name]
        for name in ("owner_p95", "greeting_p95", "greeting_p99", "webhook_p99", "queue_age")
    }
    # CNPG's exporter supplies replication measurements without granting the
    # application access to PostgreSQL's otherwise redacted replication views.
    cluster = 'namespace="gramly-crm",job="gramly-crm/gramly-crm-postgres"'
    selected.update(
        {
            "replication_streaming": f"max(cnpg_pg_replication_streaming_replicas{{{cluster}}})",
            "replication_lag_seconds": f"max(cnpg_pg_stat_replication_replay_lag_seconds{{{cluster}}})",
            "replication_lag_bytes": f"max(cnpg_pg_stat_replication_replay_diff_bytes{{{cluster}}})",
            # Read original sample timestamps first; label functions would reset
            # them. Distinct labels then keep all three ages in the union.
            "replication_metrics_age": replication_metrics_age_query(cluster),
        }
    )
    for kind in ("active", "delivery", "terminal", "view"):
        selected["diagnostics_age_" + kind] = (
            f'time()-min(welcome_queue_metrics_updated_seconds{{namespace="gramly-welcome",kind="{kind}"}})'
        )
    query = " or ".join(
        f'label_replace(({value}), "cleanup_guard", "{name}", "", "")' for name, value in selected.items()
    )
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            response = await client.get(
                PROMETHEUS + "/api/v1/query", params={"query": query, "timeout": "2s"}
            )
            response.raise_for_status()
        payload = response.json()
        if payload.get("status") != "success":
            return False
        values = {row["metric"]["cleanup_guard"]: float(row["value"][1]) for row in payload["data"]["result"]}
        measured = {name: value if math.isfinite(value) else None for name, value in values.items()}
        if not healthy_measurements(measured):
            return False
        row = (await session.execute(text(GUARD_SQL))).mappings().one()
        return not bool(row["expired_leases"])
    except Exception as exc:
        logger.warning("History cleanup guard unavailable class=%s", type(exc).__name__)
        return False


def daily_statements(now: datetime) -> dict[str, Any]:
    technical = now - timedelta(days=180)
    audit = (EventLog.level == "security") | EventLog.event_type.in_(
        (
            "welcome_admin_mutation",
            "business_subscription_expired",
            "bot_registered",
            "channel_connected",
            "channel_disconnected",
            "welcome_changed",
            "content_flow_published",
            "channel_approval_updated",
            "bot_template_applied",
        )
    )
    statements: dict[str, Any] = {}
    for model, conditions in (
        (InboxEvent, (InboxEvent.status == QueueStatus.DEAD.value, InboxEvent.received_at < technical)),
        (EventLog, (EventLog.created_at < technical,)),
        (WebSession, (WebSession.expires_at < now,)),
        (IdempotencyRecord, (IdempotencyRecord.expires_at < now,)),
        (TipSession, (TipSession.expires_at < now,)),
        (ViewPostObservation, (ViewPostObservation.observed_at < now - timedelta(days=7),)),
        (ViewCollectionRun, (ViewCollectionRun.observed_at < now - timedelta(days=14),)),
        (ViewMentionEvent, (ViewMentionEvent.observed_at < now - timedelta(days=30),)),
        (ViewChannelSnapshot, (ViewChannelSnapshot.observed_at < now - timedelta(days=90),)),
    ):
        statements[model.__tablename__] = delete(model).where(model.id.in_(_ids(model.id, *conditions)))
    statements["diagnostic_log"] = delete(EventLog).where(
        EventLog.id.in_(
            _ids(
                EventLog.id,
                ~audit,
                EventLog.created_at < now - timedelta(days=HISTORY_DAYS),
            )
        )
    )
    terminal = OwnerReply.status.in_(OWNER_TERMINAL_STATUSES)
    statements["owner_payload"] = (
        update(OwnerReply)
        .where(
            OwnerReply.update_id.in_(
                _ids(
                    OwnerReply.update_id,
                    terminal,
                    OwnerReply.payload != {},
                    func.coalesce(OwnerReply.completed_at, OwnerReply.delivered_at) < now - timedelta(days=HISTORY_DAYS),
                )
            )
        )
        .values(payload={})
    )
    statements["owner_receipt"] = delete(OwnerReply).where(
        OwnerReply.update_id.in_(
            _ids(
                OwnerReply.update_id,
                terminal,
                func.coalesce(OwnerReply.completed_at, OwnerReply.delivered_at) < technical,
            )
        )
    )
    statements["owner_action"] = delete(OwnerAction).where(
        OwnerAction.update_id.in_(
            _ids(
                OwnerAction.update_id,
                OwnerAction.completed_at < technical,
                ~exists(select(OwnerReply.update_id).where(OwnerReply.update_id == OwnerAction.update_id)),
            )
        )
    )
    statements["activation_expiry"] = (
        update(JoinRequestActivation)
        .where(
            JoinRequestActivation.id.in_(
                _ids(
                    JoinRequestActivation.id,
                    JoinRequestActivation.status.in_(("sent", "approved_without_activation")),
                    JoinRequestActivation.expires_at < now,
                )
            )
        )
        .values(status="expired", error="activation_expired")
    )
    for table in (FlowReceipt, InboxReceipt, JobReceipt):
        name = table.__tablename__
        statements[name] = text(
            f"DELETE FROM {name} WHERE ctid IN (SELECT ctid FROM {name} WHERE expires_at<now() ORDER BY expires_at LIMIT {RETENTION_BATCH_SIZE} FOR UPDATE SKIP LOCKED)"
        )
    statements["partitions"] = text(PARTITION_MAINTENANCE_SQL)
    return statements


async def maintain() -> None:
    from .retention_cleanup import (
        TERMINAL_REFERENCES,
        archive_batch,
        detach_contact_ads,
        prune_contacts,
        prune_execution_states,
        prune_terminal,
    )
    from .retention_stats import backfill_contact_registry, registry_ready
    from .setup_requests import prune_setup_requests

    now = datetime.now(UTC)
    started = monotonic()
    settings = get_settings()
    # Persist the fair cursor and checkpoints in the existing flag; locks last
    # only one bounded database batch.
    reconciled = True
    try:
        await reconcile_inbox_sources()
    except Exception as exc:
        reconciled = False
        logger.warning("Inbox reconciliation failed class=%s", type(exc).__name__)
    async with asyncio.timeout(2.5), sessions() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout='2s'"))
        flag = await session.get(FeatureFlag, "history_cleanup")
        config = dict(flag.config) if flag else {}
        enabled = bool(
            reconciled and flag and flag.enabled and config.get("registry_verified") and config.get("restore_verified")
        )
        if enabled:
            enabled = await registry_ready(session, settings.contact_registry_hmac_key)
    # Freeze the initial backlog boundary; regular cycles use a moving boundary afterwards.
    cleanup_now = datetime.fromisoformat(config["sweep_at"]) if config.get("sweep_at") else now
    safe = False

    async def guard() -> bool:
        try:
            async with asyncio.timeout(2.5), sessions() as session, session.begin():
                await session.execute(text("SET LOCAL statement_timeout='2s'"))
                return await cleanup_safe(session)
        except Exception as exc:
            logger.warning("History cleanup guard failed class=%s", type(exc).__name__)
            return False

    if enabled:
        safe = await guard()
    if enabled and not safe:
        logger.info("History maintenance paused reason=unhealthy_or_missing_guard")
    guard_checked_at = monotonic()
    statements = daily_statements(cleanup_now)
    categories = [
        "registry",
        "operations",
        "flows",
        "jobs",
        "job_history",
        "inbox",
        *TERMINAL_REFERENCES,
        "flow_execution_state",
        "content_setup",
        "contact_ads",
        "contacts",
        *statements,
        "weekly",
    ]
    cursor = int(config.get("cursor", 0)) % len(categories)
    original_cursor = cursor
    daily = dict(config.get("daily", {}))
    batch_limits = dict(config.get("batch_limits", {}))
    attempts = {name: 0 for name in categories}
    day = now.date().isoformat()
    blocked: set[str] = set()
    for _ in range(len(categories) * RETENTION_BATCHES):
        if monotonic() - started >= RUN_SECONDS - 3:
            break
        category = categories[cursor]
        cursor = (cursor + 1) % len(categories)
        if attempts[category] >= RETENTION_BATCHES or category in blocked:
            continue
        cleanup = category not in ("registry", "weekly")
        if cleanup and not safe:
            continue
        if cleanup and monotonic() - guard_checked_at >= 5:
            safe = await guard()
            guard_checked_at = monotonic()
            if not safe:
                continue
        if category == "registry" and not settings.contact_registry_hmac_key:
            continue
        rare = category in ("partitions", "weekly")
        if rare and daily.get(category) == day:
            continue
        attempts[category] += 1
        scanned = 0
        # One operation reserves two affected rows, so a limit of one would select nothing.
        minimum_batch = 2 if category == "operations" else 1
        batch_limit = max(minimum_batch, min(RETENTION_BATCH_SIZE, int(batch_limits.get(category, RETENTION_BATCH_SIZE))))
        try:
            async with asyncio.timeout(2.5), sessions() as session, session.begin():
                await session.execute(text("SET LOCAL lock_timeout = '1s'"))
                await session.execute(text("SET LOCAL statement_timeout = '2s'"))
                current = None
                if cleanup:
                    current = await session.get(FeatureFlag, "history_cleanup", with_for_update=True)
                    if (
                        not current
                        or not current.enabled
                        or not current.config.get("registry_verified")
                        or not current.config.get("restore_verified")
                    ):
                        blocked.add(category)
                        continue
                if category == "registry":
                    count = await backfill_contact_registry(
                        session, settings.contact_registry_hmac_key, limit=min(250, RETENTION_BATCH_SIZE)
                    )
                elif category in ("operations", "flows", "jobs", "job_history", "inbox"):
                    progress_key = category + "_progress"
                    progress = dict(current.config.get(progress_key, {})) if current else {}
                    count = await archive_batch(
                        session, category, cleanup_now, limit=batch_limit, progress=progress
                    )
                    if category in {"operations", "flows", "jobs"} and current:
                        current.config = {**current.config, progress_key: progress}
                        scanned = int(progress.get("last_scanned", 0))
                elif category in TERMINAL_REFERENCES:
                    progress_key = "membership_progress" if category == "channel_membership" else category + "_progress"
                    progress = dict(current.config.get(progress_key, {})) if current else {}
                    count = await prune_terminal(
                        session, category, cleanup_now, limit=batch_limit, progress=progress
                    )
                    if category in {"channel_membership", "departure_event"} and current:
                        current.config = {**current.config, progress_key: progress}
                        scanned = int(progress.get("last_scanned", 0))
                elif category == "flow_execution_state":
                    count = await prune_execution_states(session, cleanup_now, limit=batch_limit)
                elif category == "content_setup":
                    count = await prune_setup_requests(session, now, limit=batch_limit)
                elif category == "contact_ads":
                    progress = dict(current.config.get("contact_ads_progress", {})) if current else {}
                    count = await detach_contact_ads(session, cleanup_now, limit=batch_limit, progress=progress)
                    if current:
                        current.config = {**current.config, "contact_ads_progress": progress}
                        scanned = int(progress.get("last_scanned", 0))
                elif category == "contacts":
                    progress = dict(current.config.get("contacts_progress", {})) if current else {}
                    count = await prune_contacts(
                        session, cleanup_now, settings.contact_registry_hmac_key,
                        limit=batch_limit, progress=progress,
                    )
                    if current:
                        current.config = {**current.config, "contacts_progress": progress}
                        scanned = int(progress.get("last_scanned", 0))
                elif category == "weekly":
                    await ensure_weekly_snapshot(session, now=now)
                    count = 0
                else:
                    result = await session.execute(statements[category])
                    count = int(getattr(result, "rowcount", 0) or 0)
            logger.info("History maintenance batch category=%s affected=%s", category, count)
            # A protected window still advances the sweep; use the remaining bounded attempts.
            if count <= 0 and not scanned:
                blocked.add(category)
                if rare:
                    daily[category] = day
        except Exception as exc:
            blocked.add(category)
            safe = False
            if getattr(getattr(exc, "orig", exc), "sqlstate", None) == "57014":
                # Keep committed progress; retry a smaller unit within the same SQL/transaction budgets.
                batch_limits[category] = max(minimum_batch, min(batch_limit, 250) // 2)
            logger.warning("Maintenance unit failed name=%s class=%s", category, type(exc).__name__)
    if safe:
        # A transient timeout must not permanently reduce maintenance throughput.
        for category in batch_limits:
            if attempts.get(category, 0):
                batch_limits[category] = min(RETENTION_BATCH_SIZE, max(
                    2 if category == "operations" else 1, int(batch_limits[category]) * 2
                ))
    async with asyncio.timeout(2.5), sessions() as session, session.begin():
        await session.execute(text("SET LOCAL lock_timeout='1s'"))
        flag = await session.get(FeatureFlag, "history_cleanup", with_for_update=True)
        if flag:
            # Do not overwrite an administrator's gate changes during cleanup.
            flag.config = {
                **flag.config,
                "cursor": (cursor + 1) % len(categories) if cursor == original_cursor else cursor,
                "daily": daily,
                "batch_limits": batch_limits,
                "last_attempt_at": now.isoformat(),
                "last_guard_safe": safe,
            }


async def bounded_run() -> None:
    settings = get_settings()
    engine = build_engine(
        settings.model_copy(
            update={
                "database_url": settings.owner_database_url or settings.database_url,
                "database_pool_size": 1,
                "database_max_overflow": 0,
            }
        )
    )

    @event.listens_for(engine.sync_engine, "connect")
    def configure_maintenance(connection: Any, _: Any) -> None:
        async def configure(driver: Any) -> None:
            async with asyncio.timeout(2.5):
                for setting in ("jit", "enable_hashjoin", "enable_mergejoin", "enable_material"):
                    await driver.execute(f"SET {setting}=off", timeout=2)

        # This engine owns its only connection; application pools remain untouched.
        connection.run_async(configure)

    token = _sessions.set(async_sessionmaker(engine, expire_on_commit=False))
    try:
        async with asyncio.timeout(RUN_SECONDS):
            await maintain()
    finally:
        _sessions.reset(token)
        await engine.dispose()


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


def run() -> None:
    global RETENTION_BATCH_SIZE, RETENTION_BATCHES
    parser = argparse.ArgumentParser()
    parser.add_argument("--canary", action="store_true", help="One small database batch per category")
    if parser.parse_args().canary:
        RETENTION_BATCH_SIZE, RETENTION_BATCHES = 10, 1
    logging.basicConfig(level=logging.INFO)
    asyncio.run(bounded_run())


if __name__ == "__main__":
    run()
