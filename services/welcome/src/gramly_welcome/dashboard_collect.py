"""One bounded scheduled sampler; no dispatch, payload scans or HTTP cache warming."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import Date, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .audience import reachable_contacts
from .config import get_settings
from .dashboard_snapshots import snapshot_key
from .db import build_engine, database_failure_category
from .models import AdImpression, Contact, DashboardSnapshot, FeatureFlag, ManagedBot, WeeklyBusinessSnapshot
from .queue_metrics import diagnostic_redis

logger = logging.getLogger(__name__)
PROMETHEUS = "http://kube-prometheus-stack-prometheus.observability:9090"
DAY = "timezone('Europe/Minsk', {field})::date"
QUERIES = {
    "users": """SELECT count(*) AS total,count(*) FILTER(WHERE first_seen_at>=:since AND first_seen_at<:until) AS new,
    count(*) FILTER(WHERE last_seen_at>=:since AND last_seen_at<=:until) AS active FROM owner_service_activity WHERE service=:product""",
    "new_users": "SELECT "
    + DAY.format(field="first_seen_at")
    + " AS date,count(*) AS value FROM owner_service_activity WHERE service=:product AND first_seen_at>=:since AND first_seen_at<:until GROUP BY 1 ORDER BY 1",
    "hello_usage": """SELECT status,sum(value)::bigint AS value FROM (
      SELECT d.status,count(*) AS value FROM flow_delivery d JOIN content_flow_version v ON v.id=d.version_id JOIN content_flow f ON f.id=v.flow_id
      WHERE f.kind='welcome' AND d.created_at>=:since AND d.created_at<:until GROUP BY d.status
      UNION ALL SELECT status,sum(count) FROM delivery_history_daily WHERE kind='welcome' AND day>=timezone('Europe/Minsk',:since)::date AND day<=timezone('Europe/Minsk',:until)::date GROUP BY status
    ) h GROUP BY status""",
    "hello_series": """SELECT date,status,sum(value)::bigint AS value FROM (
      SELECT timezone('Europe/Minsk',d.created_at)::date AS date,d.status,count(*) AS value FROM flow_delivery d JOIN content_flow_version v ON v.id=d.version_id JOIN content_flow f ON f.id=v.flow_id
      WHERE f.kind='welcome' AND d.created_at>=:since AND d.created_at<:until GROUP BY 1,2
      UNION ALL SELECT day,status,count FROM delivery_history_daily WHERE kind='welcome' AND day>=timezone('Europe/Minsk',:since)::date AND day<=timezone('Europe/Minsk',:until)::date
    ) h GROUP BY 1,2 ORDER BY 1""",
    "hello_inventory": """SELECT (SELECT count(*) FROM managed_bot WHERE is_active) AS bots,
    (SELECT count(*) FROM channel WHERE is_active) AS channels""",
    "hello_dialogs": "SELECT "
    + DAY.format(field="personal_dialog_started_at")
    + " AS date,count(*) AS value FROM contact WHERE personal_dialog_started_at>=:since AND personal_dialog_started_at<:until GROUP BY 1 ORDER BY 1",
    "view_usage": """SELECT kind,status,count(*) AS value,sum(target_count) AS targets FROM view_analysis_request
    WHERE accepted_at>=:since AND accepted_at<:until GROUP BY kind,status""",
    "view_series": "SELECT "
    + DAY.format(field="accepted_at")
    + " AS date,kind,status,count(*) AS value,sum(target_count) AS targets FROM view_analysis_request WHERE accepted_at>=:since AND accepted_at<:until GROUP BY 1,2,3 ORDER BY 1",
    "view_tracking": "SELECT collected_at AS since FROM dashboard_snapshot WHERE key='view:tracking'",
    "payments": """SELECT (SELECT count(*) FROM subscription s JOIN plan p ON p.id=s.plan_id
     WHERE p.slug='business' AND s.status='active' AND (s.ends_at IS NULL OR s.ends_at>:until)) AS business,
    count(*) FILTER(WHERE status IN ('paid','refunded') AND paid_at>=:since AND paid_at<:until) AS paid_count,
    coalesce(sum(amount_rub) FILTER(WHERE status IN ('paid','refunded') AND paid_at>=:since AND paid_at<:until),0) AS gross_rub,
    count(*) FILTER(WHERE status='refunded' AND refunded_at>=:since AND refunded_at<:until) AS refund_count,
    coalesce(sum(amount_rub) FILTER(WHERE status='refunded' AND refunded_at>=:since AND refunded_at<:until),0) AS refund_rub
    FROM payment WHERE paid_at>=:since OR refunded_at>=:since""",
    "payments_series": "SELECT "
    + DAY.format(field="paid_at")
    + " AS date,count(*) AS value,sum(amount_rub) AS rub FROM payment WHERE status IN ('paid','refunded') AND paid_at>=:since AND paid_at<:until GROUP BY 1 ORDER BY 1",
}
PROM: dict[str, dict[str, str]] = {
    "hello": {
        "owner_p95": 'histogram_quantile(0.95,sum by(le)(rate(welcome_owner_response_latency_seconds_bucket{namespace="gramly-welcome"}[5m])))',
        "greeting_p95": 'histogram_quantile(0.95,sum by(le)(rate(welcome_urgent_schedule_lag_seconds_bucket{namespace="gramly-welcome"}[5m])))',
        "greeting_p99": 'histogram_quantile(0.99,sum by(le)(rate(welcome_urgent_schedule_lag_seconds_bucket{namespace="gramly-welcome"}[5m])))',
        "webhook_p99": 'histogram_quantile(0.99,sum by(le)(rate(welcome_webhook_duration_seconds_bucket{namespace="gramly-welcome",source!="view"}[5m])))',
        "queue_age": 'max(welcome_oldest_pending_age_seconds{namespace="gramly-welcome"})',
        "queue_depth": 'sum(max by(queue)(welcome_queue_depth{namespace="gramly-welcome",status="actionable"}))',
        "failures": 'sum(increase(welcome_delivery_failure_reasons_total{namespace="gramly-welcome"}[5m]))',
        "expired": 'sum(increase(welcome_join_request_greetings_total{namespace="gramly-welcome",result="expired"}[5m]))',
        "ready": 'sum(kube_pod_status_ready{namespace="gramly-welcome",condition="false"} * on(namespace,pod) group_left() (kube_pod_status_phase{namespace="gramly-welcome",phase="Running"} == 1))',
        "restarts": 'sum(increase(kube_pod_container_status_restarts_total{namespace="gramly-welcome"}[5m]))',
        "diagnostics_age": 'time()-min(welcome_queue_metrics_updated_seconds{namespace="gramly-welcome",kind!="view"})',
    },
    "view": {
        "queue_depth": 'max(welcome_view_queue_depth{namespace="gramly-welcome"})',
        "queue_age": 'max(welcome_view_oldest_pending_age_seconds{namespace="gramly-welcome"})',
        "failures": 'max(welcome_view_collection_failures_last_hour{namespace="gramly-welcome"})',
        "last_collection_age": 'max(welcome_view_last_success_age_seconds{namespace="gramly-welcome"})',
        "paused": 'max(welcome_view_hello_paused{namespace="gramly-welcome"})',
        "diagnostics_age": 'time()-min(welcome_queue_metrics_updated_seconds{namespace="gramly-welcome",kind="view"})',
    },
}


def period(days: int, now: datetime) -> datetime:
    local = now.astimezone(ZoneInfo("Europe/Minsk"))
    return (local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)).astimezone(
        UTC
    )


async def rows(session: AsyncSession, name: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    return [dict(row) for row in (await session.execute(text(QUERIES[name]), params)).mappings()]


async def sample(session: AsyncSession, product: str, block: str, params: dict[str, Any],
                 sources: dict[str, Any] | None = None) -> dict[str, Any]:
    def source(name: str) -> Any:
        if sources is None or sources.get(name) is None:
            raise RuntimeError("Dashboard source unavailable: " + name)
        return sources[name]

    def history() -> list[Any]:
        first_day = params["since"].astimezone(ZoneInfo("Europe/Minsk")).date()
        return [row for row in source("history") if row.day >= first_day]

    if block == "users":
        return {
            **(await rows(session, "users", params))[0],
            "series": await rows(session, "new_users", params),
        }
    if block == "usage":
        series = ([{"date": row.day, "status": row.status, "value": int(row.count)}
                   for row in sorted(history(), key=lambda row: (row.day, row.status)) if row.kind == "welcome"]
                  if product == "hello" and sources is not None
                  else await rows(session, product + "_series", params))
        usage_totals: dict[tuple[str, str], dict[str, Any]] = {}
        for usage_row in series:
            key = (str(usage_row.get("kind", "")), usage_row["status"])
            total = usage_totals.setdefault(key, {"status": usage_row["status"], "value": 0})
            total["value"] += usage_row["value"]
            if product == "view":
                total["kind"] = usage_row["kind"]
                total["targets"] = total.get("targets", 0) + usage_row["targets"]
        data: dict[str, Any] = {"totals": list(usage_totals.values()), "series": series}
        if product == "hello" and sources is not None:
            inventory, audience = source("inventory"), source("audience")
            data.update({"bots": inventory["bots"]["active"], "channels": inventory["channels"],
                         "bot_subscriptions": audience["audience"]["bot_subscriptions"],
                         "audience": audience["audience"]["unique_people"],
                         "audience_owners": audience["audience_owners"],
                         "contacts_current": audience["audience"]["all_contacts"],
                         "contacts_ever": audience["contacts_ever"]})
            first_day = params["since"].astimezone(ZoneInfo("Europe/Minsk")).date()
            data["dialogs"] = [row for row in source("dialogs") if row["date"] >= first_day]
        elif product == "hello":
            data.update((await rows(session, "hello_inventory", params))[0])
            audience = (await session.execute(select(
                func.count(Contact.id).label("bot_subscriptions"),
                func.count(func.distinct(Contact.telegram_id)).label("audience"),
                func.count(func.distinct(ManagedBot.owner_id)).label("audience_owners"),
            ).join(ManagedBot, ManagedBot.id == Contact.bot_id).where(*reachable_contacts()))).mappings().one()
            data.update(audience)
            data["contacts_current"] = int(await session.scalar(select(func.count(Contact.id))) or 0)
            from .retention_stats import contacts_ever_query, registry_ready
            data["contacts_ever"] = (int(await session.scalar(select(contacts_ever_query())) or 0)
                if await registry_ready(session, get_settings().contact_registry_hmac_key) else None)
            data["dialogs"] = await rows(session, "hello_dialogs", params)
        else:
            data["tracking_since"] = (await rows(session, "view_tracking", params))[0]["since"]
        return data
    if block == "finance":
        data = (await rows(session, "payments", params))[0]
        data["settled_total"] = int(await session.scalar(text("SELECT count(*) FROM payment WHERE status IN ('paid','refunded')")) or 0)
        data["net_rub"] = data["gross_rub"] - data["refund_rub"]
        data["series"] = await rows(session, "payments_series", params)
        return data
    if block == "advertising":
        from .admin_dashboard_metrics import advertising_delivery_status

        condition = (AdImpression.selected_at >= params["since"]) & (
            AdImpression.selected_at < params["until"]
        )
        calls, status = advertising_delivery_status(condition)
        day = func.cast(func.timezone("Europe/Minsk", AdImpression.selected_at), Date)
        values = (
            (
                await session.execute(
                    select(
                        day.label("date"),
                        status.label("status"),
                        func.count(AdImpression.id).label("value"),
                        func.count(AdImpression.id)
                        .filter((status == "sent") & AdImpression.first_clicked_at.is_not(None))
                        .label("clicked"),
                        func.coalesce(func.sum(AdImpression.click_count).filter(status == "sent"), 0).label(
                            "clicks"
                        ),
                    )
                    .outerjoin(calls, calls.c.impression_id == AdImpression.id)
                    .where(condition)
                    .group_by(day, status)
                    .order_by(day)
                )
            )
            .mappings()
            .all()
        )
        totals: dict[str, int] = {}
        for row in values:
            totals[row["status"]] = totals.get(row["status"], 0) + row["value"]
        sent = totals.get("sent", 0)
        clicked = sum(row["clicked"] for row in values)
        return {
            "totals": [{"status": key, "value": value} for key, value in totals.items()],
            "series": [dict(row) for row in values],
            "clicks": sum(row["clicks"] for row in values),
            "delivered": sent,
            "clicked_deliveries": clicked,
            "ctr": 100 * clicked / sent if sent else None,
        }
    from .admin_dashboard_metrics import legacy_dashboard

    if sources is not None:
        common = {**source("inventory"), **source("audience"), **source("activation"),
                  "commercial": source("commercial"), "weekly_snapshots": source("weekly_snapshots")}
        return await legacy_dashboard(session, int(params["days"]), as_of=params["until"],
                                      common=common, history_rows=history())
    return await legacy_dashboard(session, int(params["days"]))


async def publish(sessions: Any, redis: Any, key: str, data: dict[str, Any], now: datetime) -> None:
    data = json.loads(
        json.dumps(data, default=lambda value: value.isoformat() if isinstance(value, date) else str(value))
    )
    async with asyncio.timeout(2.5), sessions() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout='2s'"))
        await session.execute(text("SET LOCAL lock_timeout='1s'"))
        await session.execute(
            insert(DashboardSnapshot)
            .values(key=key, payload=data, collected_at=now)
            .on_conflict_do_update(
                index_elements=[DashboardSnapshot.key], set_={"payload": data, "collected_at": now}
            )
        )
    try:
        await redis.set(
            "welcome:dashboard:" + key, json.dumps({"data": data, "collected_at": now.isoformat()}), ex=86400
        )
    except Exception:
        logger.warning("Dashboard cache write unavailable")


async def collect_prom(client: httpx.AsyncClient, product: str, hours: int, now: datetime) -> dict[str, Any]:
    # Seven-day combined queries exceed 2s; measure fixed metrics sequentially.
    series: dict[str, Any] = {name: [] for name in PROM[product]}
    for name, value in PROM[product].items():
        query = f'label_replace(({value}), "dashboard_metric", "{name}", "", "")'
        started = time.monotonic()
        try:
            async with asyncio.timeout(2.5):
                response = await client.get(
                    PROMETHEUS + "/api/v1/query_range",
                    params={
                        "query": query,
                        "start": (now - timedelta(hours=hours)).timestamp(),
                        "end": now.timestamp(),
                        "step": 600 if hours <= 24 else 7200,
                        "timeout": "2s",
                    },
                )
                response.raise_for_status()
                body = response.json()
                if body.get("status") != "success":
                    raise RuntimeError("Prometheus query failed")
                for row in body["data"]["result"]:
                    if row["metric"].get("dashboard_metric") == name:
                        series[name] = [
                            {"at": float(at), "value": float(value) if math.isfinite(float(value)) else None}
                            for at, value in row["values"]
                        ]
        except Exception as exc:
            logger.warning("Dashboard reliability phase=%s product=%s hours=%d class=%s duration_ms=%d",
                           name, product, hours, type(exc).__name__, round((time.monotonic() - started) * 1000))
            raise
        logger.info("Dashboard reliability phase=%s product=%s hours=%d duration_ms=%d",
                    name, product, hours, round((time.monotonic() - started) * 1000))
    return {"series": series, "range_hours": hours}


async def collect_sources(sessions: Any, now: datetime) -> dict[str, Any]:
    """Measure shared facts once; incomplete sources cannot refresh dependent blocks."""
    from .admin_dashboard_metrics import (
        dashboard_activation,
        dashboard_audience,
        dashboard_inventory,
        delivery_daily_rows,
    )
    from .business_metrics import live_business_metrics

    async def weekly(session: AsyncSession) -> list[Any]:
        return list(await session.scalars(select(WeeklyBusinessSnapshot)
            .order_by(WeeklyBusinessSnapshot.week_start.desc()).limit(16)))

    params = {"since": period(90, now), "until": now}
    phases = {
        "inventory": lambda session: dashboard_inventory(session, now),
        "audience": dashboard_audience,
        "activation": lambda session: dashboard_activation(session, now),
        "history": lambda session: delivery_daily_rows(session, params["since"], now),
        "dialogs": lambda session: rows(session, "hello_dialogs", params),
        "commercial": lambda session: live_business_metrics(session, now=now),
        "weekly_snapshots": weekly,
    }
    sources: dict[str, Any] = {}
    for phase, query in phases.items():
        started = time.monotonic()
        try:
            async with asyncio.timeout(2.5), sessions() as session, session.begin():
                await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                await session.execute(text("SET LOCAL statement_timeout='2s'"))
                await session.execute(text("SET LOCAL lock_timeout='1s'"))
                if phase == "audience":
                    # Sparse, correlated contact flags can make a repeated nested scan look cheap.
                    await session.execute(text("SET LOCAL enable_nestloop=off"))
                sources[phase] = await query(session)
        except Exception as exc:
            sources[phase] = None
            logger.warning("Dashboard source stale phase=%s class=%s category=%s elapsed_ms=%d",
                           phase, type(exc).__name__, database_failure_category(exc),
                           round((time.monotonic() - started) * 1000))
    return sources


async def update_public_post(sessions: Any, inventory: dict[str, Any] | None, now: datetime) -> None:
    try:
        async with asyncio.timeout(2.5), sessions() as session, session.begin():
            await session.execute(text("SET LOCAL statement_timeout='2s'"))
            enabled = await session.scalar(select(FeatureFlag.enabled).where(
                FeatureFlag.key == "public_live_statistics"))
        if enabled is True:
            from .public_stats import update_post

            await update_post(sessions, inventory, now)
    except Exception as exc:
        logger.warning("Public statistics phase deferred class=%s", type(exc).__name__)


async def collect() -> None:
    # Cold TLS setup in the 200m collector takes longer than the warm worker budget.
    redis: Any = diagnostic_redis(connect_timeout=1)
    lock = "welcome:dashboard:collector-lock"
    token = uuid4().hex
    engine = build_engine(
        get_settings().model_copy(update={"database_pool_size": 1, "database_max_overflow": 0})
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        if not await redis.set(lock, token, nx=True, ex=300):
            return
        now = datetime.now(UTC)
        sources = await collect_sources(sessions, now)
        for product in ("hello", "view"):
            for days in (7, 30, 90):
                params = {"since": period(days, now), "until": now, "product": product, "days": days}
                blocks = (
                    ("users", "usage", "finance", "advertising", "legacy")
                    if product == "hello"
                    else ("users", "usage")
                )
                for block in blocks:
                    try:
                        async with asyncio.timeout(2.5), sessions() as session, session.begin():
                            await session.execute(
                                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                            )
                            await session.execute(text("SET LOCAL statement_timeout='2s'"))
                            await session.execute(text("SET LOCAL lock_timeout='1s'"))
                            data = await sample(session, product, block, params,
                                                sources if product == "hello" else None)
                            data["period_start"] = params["since"]
                            data["period_end"] = now
                        await publish(sessions, redis, snapshot_key(product, days, block), data, now)
                    except Exception as exc:
                        logger.warning(
                            "Dashboard block stale product=%s days=%s block=%s class=%s",
                            product,
                            days,
                            block,
                            type(exc).__name__,
                        )
        await update_public_post(sessions, sources.get("inventory"), now)
        async with httpx.AsyncClient(timeout=2, limits=httpx.Limits(max_connections=1)) as client:
            for product in ("hello", "view"):
                for label, hours in (("24h", 24), ("7d", 168)):
                    try:
                        data = await collect_prom(client, product, hours, now)
                        if product == "view":
                            async with asyncio.timeout(2.5), sessions() as session, session.begin():
                                await session.execute(text("SET LOCAL statement_timeout='2s'"))
                                data["pool"] = [
                                    dict(row)
                                    for row in (
                                        await session.execute(
                                            text(
                                                "SELECT status,count(*) AS value FROM view_mtproto_account GROUP BY status"
                                            )
                                        )
                                    ).mappings()
                                ]
                        await publish(
                            sessions, redis, snapshot_key(product, 30, "reliability:" + label), data, now
                        )
                    except Exception as exc:
                        logger.warning(
                            "Dashboard reliability stale product=%s class=%s", product, type(exc).__name__
                        )
        # Bounded maintenance; a failed cleanup does not block serving snapshots.
        async with asyncio.timeout(2.5), sessions() as session, session.begin():
            await session.execute(text("SET LOCAL statement_timeout='2s'"))
            await session.execute(
                text(
                    "DELETE FROM view_analysis_request WHERE update_id IN (SELECT update_id FROM view_analysis_request WHERE accepted_at<now()-interval '120 days' AND status IN ('completed','partial','failed') ORDER BY accepted_at LIMIT 1000)"
                )
            )
    finally:
        try:
            await redis.eval(
                "if redis.call('GET',KEYS[1])==ARGV[1] then return redis.call('DEL',KEYS[1]) end",
                1,
                lock,
                token,
            )
        finally:
            await redis.aclose()
            await engine.dispose()


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(collect())
