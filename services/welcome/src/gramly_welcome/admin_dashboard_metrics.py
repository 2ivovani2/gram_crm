"""Product-facing admin aggregates. No contact identities leave this module."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, exists, func, literal, or_, select, true, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Select

from .audience import reachable_contacts as reachable_contacts
from .business_metrics import live_business_metrics
from .models import (
    AdImpression,
    Channel,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    DeliveryHistoryDaily,
    DeliveryOperation,
    FlowDelivery,
    ManagedBot,
    Owner,
    Payment,
    SubscriberChallenge,
    WeeklyBusinessSnapshot,
)


@dataclass(frozen=True)
class DeliveryDailyRow:
    day: Any
    status: str
    kind: str
    count: int
    expired_window_count: int


async def delivery_daily_rows(session: AsyncSession, since: datetime, as_of: datetime) -> list[Any]:
    # Keep the large delivery aggregate independent of the tiny expired-operation index.
    day = func.date(func.timezone("Europe/Minsk", FlowDelivery.created_at))
    bounds = (FlowDelivery.created_at >= since, FlowDelivery.created_at < as_of)
    daily = select(
        day.label("day"), FlowDelivery.status, FlowDelivery.version_id,
        func.count().label("count"),
        func.sum(case((FlowDelivery.retention_expired_window, 1), else_=0)).label("expired_window_count"),
    ).where(*bounds).group_by(day, FlowDelivery.status, FlowDelivery.version_id).subquery()
    live = select(
        daily.c.day, daily.c.status, ContentFlow.kind, daily.c.count, daily.c.expired_window_count,
    ).join(ContentFlowVersion, ContentFlowVersion.id == daily.c.version_id).join(
        ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id,
    )
    archived = select(
        DeliveryHistoryDaily.day, DeliveryHistoryDaily.status, DeliveryHistoryDaily.kind,
        DeliveryHistoryDaily.count, DeliveryHistoryDaily.expired_window_count,
    ).where(
        DeliveryHistoryDaily.day >= since.astimezone(ZoneInfo("Europe/Minsk")).date(),
        DeliveryHistoryDaily.day <= (as_of-timedelta(microseconds=1)).astimezone(ZoneInfo("Europe/Minsk")).date(),
    )
    expired = select(DeliveryOperation.flow_delivery_id).where(
        DeliveryOperation.error == "join_request_window_expired",
    ).distinct().subquery()
    # Bound each expiry lookup to its primary key, without rescanning all live chains.
    expired_delivery = select(FlowDelivery.created_at, FlowDelivery.status, FlowDelivery.version_id).where(
        FlowDelivery.id == expired.c.flow_delivery_id, *bounds, FlowDelivery.retention_expired_window.is_(False),
    ).limit(1).lateral()
    expired_day = func.date(func.timezone("Europe/Minsk", expired_delivery.c.created_at))
    expiries = select(
        expired_day.label("day"), expired_delivery.c.status, ContentFlow.kind, literal(0).label("count"),
        func.count().label("expired_window_count"),
    ).select_from(expired).join(expired_delivery, true()).join(
        ContentFlowVersion, ContentFlowVersion.id == expired_delivery.c.version_id,
    ).join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id).group_by(
        expired_day, expired_delivery.c.status, ContentFlow.kind,
    )
    counts = (await session.execute(union_all(live, archived, expiries))).all()
    totals: dict[tuple[Any, str, str], list[int]] = {}
    for row in counts:
        value = totals.setdefault((row.day, row.status, row.kind), [0, 0])
        value[0] += int(row._mapping["count"])
        value[1] += int(row.expired_window_count)
    return [DeliveryDailyRow(*key, *value) for key, value in totals.items()]


def completed_delivery_exists(model: type[FlowDelivery] | type[DeliveryHistoryDaily]) -> ColumnElement[bool]:
    published = aliased(ContentFlowVersion)
    return exists(select(model.bot_id).join(Channel, Channel.id == model.channel_id).join(
        ContentFlowVersion, ContentFlowVersion.id == model.version_id,
    ).join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id).join(
        published, published.flow_id == ContentFlow.id,
    ).where(
        model.bot_id == ManagedBot.id, Channel.is_active.is_(True), model.status == "completed",
        ContentFlow.is_active.is_(True), published.status == "published", ContentFlow.kind == "welcome",
    ).correlate(ManagedBot))


def high_activity_owner_ids(as_of: datetime) -> Select[tuple[int]]:
    published_welcome = exists(select(ContentFlow.id).join(
        ContentFlowVersion, ContentFlowVersion.flow_id == ContentFlow.id,
    ).where(
        ContentFlow.bot_id == ManagedBot.id, ContentFlow.kind == "welcome",
        ContentFlow.is_active.is_(True), ContentFlowVersion.status == "published",
    ).correlate(ManagedBot))
    weekly_owner_contacts = (
        select(ManagedBot.owner_id.label("owner_id"), Contact.telegram_id.label("telegram_id"))
        .join(ManagedBot, ManagedBot.id == Contact.bot_id)
        .where(
            ManagedBot.is_active.is_(True), published_welcome,
            Contact.first_seen_at >= as_of - timedelta(days=7), Contact.first_seen_at < as_of,
        )
        .distinct()
        .subquery()
    )
    return (
        select(weekly_owner_contacts.c.owner_id)
        .group_by(weekly_owner_contacts.c.owner_id)
        .having(func.count() > 100)
    )


async def dashboard_inventory(session: AsyncSession, as_of: datetime) -> dict[str, Any]:
    bot_rows = (
        await session.execute(
            select(ManagedBot.is_active, func.count(ManagedBot.id))
            .group_by(ManagedBot.is_active)
        )
    ).all()
    bot_counts = {bool(active): int(count) for active, count in bot_rows}
    owners_with_bots = int(
        await session.scalar(
            select(func.count(func.distinct(ManagedBot.owner_id))).where(ManagedBot.is_active.is_(True))
        ) or 0
    )

    from .private_subscriptions import business_access_condition
    owner_counts = (await session.execute(select(
        func.count(Owner.id), func.count(Owner.id).filter(business_access_condition(Owner.id, as_of)),
    ))).one()
    channels = int(await session.scalar(select(func.count(Channel.id)).where(Channel.is_active.is_(True))) or 0)
    return {"bots": {"active": bot_counts.get(True, 0), "inactive": bot_counts.get(False, 0)},
            "owners_with_bots": owners_with_bots, "owners_total": int(owner_counts[0]),
            "business_active": int(owner_counts[1]), "channels": channels}


async def dashboard_audience(session: AsyncSession) -> dict[str, Any]:
    audience = (
        await session.execute(
            select(
                func.count(Contact.id),
                func.count(func.distinct(Contact.telegram_id)),
                func.count(func.distinct(ManagedBot.owner_id)),
            )
            .join(ManagedBot, ManagedBot.id == Contact.bot_id)
            .where(*reachable_contacts())
        )
    ).one()
    all_contacts = int(await session.scalar(select(func.count(Contact.id))) or 0)

    from .config import get_settings
    from .retention_stats import contacts_ever_query, registry_ready
    contacts_ever = (int(await session.scalar(select(contacts_ever_query())) or 0)
        if await registry_ready(session, get_settings().contact_registry_hmac_key) else None)
    return {"audience": {"unique_people": int(audience[1]), "bot_subscriptions": int(audience[0]),
                         "all_contacts": all_contacts}, "audience_owners": int(audience[2]),
            "contacts_ever": contacts_ever}


async def dashboard_activation(session: AsyncSession, as_of: datetime) -> dict[str, Any]:
    high_activity = int(
        await session.scalar(
            select(func.count()).select_from(high_activity_owner_ids(as_of).subquery())
        ) or 0
    )
    with_channel = int(
        await session.scalar(
            select(func.count(func.distinct(ManagedBot.owner_id)))
            .join(Channel, Channel.bot_id == ManagedBot.id)
            .where(ManagedBot.is_active.is_(True), Channel.is_active.is_(True))
        ) or 0
    )
    with_published = int(
        await session.scalar(
            select(func.count(func.distinct(ManagedBot.owner_id)))
            .join(Channel, Channel.bot_id == ManagedBot.id)
            .join(ContentFlow, ContentFlow.bot_id == ManagedBot.id)
            .join(ContentFlowVersion, ContentFlowVersion.flow_id == ContentFlow.id)
            .where(
                ManagedBot.is_active.is_(True), Channel.is_active.is_(True), ContentFlow.is_active.is_(True),
                ContentFlow.kind == "welcome", ContentFlowVersion.status == "published",
            )
        ) or 0
    )
    # Existence is an owner milestone; do not enumerate their entire delivery history.
    with_delivery = int(
        await session.scalar(
            select(func.count(func.distinct(ManagedBot.owner_id))).where(
                ManagedBot.is_active.is_(True),
                or_(completed_delivery_exists(FlowDelivery), completed_delivery_exists(DeliveryHistoryDaily)),
            )
        ) or 0
    )
    return {"high_activity": high_activity,
            "funnel": {"with_channel": with_channel, "with_published_welcome": with_published,
                       "with_completed_delivery": with_delivery}}


async def product_dashboard_metrics(
    session: AsyncSession, *, as_of: datetime, since: datetime, history_rows: list[Any] | None = None,
    common: dict[str, Any] | None = None,
) -> dict[str, object]:
    if common is None:
        common = {**await dashboard_inventory(session, as_of),
                  **await dashboard_audience(session), **await dashboard_activation(session, as_of)}
    week_since = as_of - timedelta(days=7)
    # A refunded invoice was paid before the refund. Use paid_at for gross and
    # refunded_at for outgoing money, so a later refund can make net negative.
    paid_statuses = ("paid", "refunded")
    paid = (
        await session.execute(
            select(
                func.count(Payment.id),
                func.coalesce(func.sum(Payment.amount_rub), 0),
                func.count(func.distinct(Payment.owner_id)),
            ).where(
                Payment.status.in_(paid_statuses),
                Payment.paid_at >= since,
                Payment.paid_at < as_of,
            )
        )
    ).one()
    refunded = (
        await session.execute(
            select(func.count(Payment.id), func.coalesce(func.sum(Payment.amount_rub), 0))
            .where(Payment.status == "refunded", Payment.refunded_at >= since, Payment.refunded_at < as_of)
        )
    ).one()
    providers = (
        await session.execute(
            select(Payment.provider, func.count(Payment.id), func.coalesce(func.sum(Payment.amount_rub), 0))
            .where(Payment.status.in_(paid_statuses), Payment.paid_at >= since, Payment.paid_at < as_of)
            .group_by(Payment.provider)
        )
    ).all()
    gross = Decimal(paid[1])
    refund_amount = Decimal(refunded[1])

    if history_rows is None:
        history_rows = await delivery_daily_rows(session, since, as_of)
    delivery_counts: dict[str, int] = {}
    expired = 0
    for row in history_rows:
        if row.kind == "welcome":
            delivery_counts[row.status] = delivery_counts.get(row.status, 0) + int(row.count)
            expired += int(row.expired_window_count)
    payment_day = func.date(func.timezone("UTC", Payment.paid_at))
    consent_day = func.date(func.timezone("UTC", SubscriberChallenge.completed_at))
    payments_daily = (
        await session.execute(
            select(payment_day, func.count(Payment.id), func.coalesce(func.sum(Payment.amount_rub), 0))
            .where(Payment.status.in_(paid_statuses), Payment.paid_at >= since, Payment.paid_at < as_of)
            .group_by(payment_day)
            .order_by(payment_day)
        )
    ).all()
    consents_daily = (
        await session.execute(
            select(consent_day, func.count(func.distinct(Contact.telegram_id)))
            .select_from(SubscriberChallenge)
            .join(Contact, Contact.id == SubscriberChallenge.contact_id)
            .where(
                SubscriberChallenge.status == "passed",
                SubscriberChallenge.completed_at >= since,
                SubscriberChallenge.completed_at < as_of,
            )
            .group_by(consent_day)
            .order_by(consent_day)
        )
    ).all()

    return {
        "bots": common["bots"],
        "owners_with_bots": common["owners_with_bots"],
        "high_activity_owners": {"count": common["high_activity"], "threshold": 100, "window_start": week_since.isoformat()},
        "audience": common["audience"],
        "payment_metrics": {
            "paid_count": int(paid[0]), "gross_rub": str(gross), "paying_owners": int(paid[2]),
            "refund_count": int(refunded[0]), "refund_rub": str(refund_amount), "net_rub": str(gross - refund_amount),
            "by_provider": {str(provider): {"count": int(count), "gross_rub": str(amount)} for provider, count, amount in providers},
        },
        "activation_funnel": {
            "owners": common["owners_total"], "with_bot": common["owners_with_bots"],
            **common["funnel"],
        },
        "delivery_health": {
            "completed": delivery_counts.get("completed", 0), "partial": delivery_counts.get("partial", 0),
            "send_failed": delivery_counts.get("failed", 0),
            "unreachable": delivery_counts.get("unreachable", 0),
            "cancelled": delivery_counts.get("cancelled", 0),
            # Keep the old combined field for clients of the existing dashboard API.
            "failed": delivery_counts.get("failed", 0) + delivery_counts.get("unreachable", 0),
            "expired_join_windows": expired,
        },
        "growth_series": {
            "payments": [{"date": str(day), "count": int(count), "gross_rub": str(amount)} for day, count, amount in payments_daily],
            "new_consents": [{"date": str(day), "count": int(count)} for day, count in consents_daily],
        },
    }


async def legacy_dashboard(
    session: AsyncSession,
    days: int = 30,
    *, as_of: datetime | None = None, common: dict[str, Any] | None = None,
    history_rows: list[Any] | None = None,
) -> dict[str, object]:
    days = max(7, min(days, 90))
    as_of = as_of or datetime.now(UTC)
    from .dashboard_collect import period
    since = period(days, as_of)
    if common is None:
        common = {**await dashboard_inventory(session, as_of),
                  **await dashboard_audience(session), **await dashboard_activation(session, as_of)}
    owners_total = common["owners_total"]
    owner_counts = (await session.execute(select(
        func.count(Owner.id).filter(Owner.created_at >= since),
        func.count(Owner.id).filter(Owner.last_seen_at >= since),
    ))).one()
    owners_new, owners_active = map(int, owner_counts)
    business_active = common["business_active"]
    bot_count = common["bots"]["active"]
    channel_count = common["channels"]
    contact_count = common["audience"]["all_contacts"]
    if history_rows is None:
        history_rows = await delivery_daily_rows(session, since, as_of)
    deliveries: dict[str, int] = {}
    series: dict[Any, dict[str, int]] = {}
    for row in history_rows:
        count = int(row.count)
        deliveries[row.status] = deliveries.get(row.status, 0) + count
        daily = series.setdefault(row.day, {"total":0,"failed":0})
        daily["total"] += count
        if row.status in ("failed","partial","unreachable"):
            daily["failed"] += count
    paid = (
        await session.execute(
            select(func.count(Payment.id), func.coalesce(func.sum(Payment.amount_rub), 0)).where(
                Payment.status == "paid", Payment.paid_at >= since
            )
        )
    ).one()
    owner_series = (
        await session.execute(
            select(func.date(Owner.created_at), func.count(Owner.id))
            .where(Owner.created_at >= since)
            .group_by(func.date(Owner.created_at))
            .order_by(func.date(Owner.created_at))
        )
    ).all()
    payment_series = (
        await session.execute(
            select(func.date(Payment.paid_at), func.coalesce(func.sum(Payment.amount_rub), 0))
            .where(Payment.status == "paid", Payment.paid_at >= since)
            .group_by(func.date(Payment.paid_at))
            .order_by(func.date(Payment.paid_at))
        )
    ).all()
    commercial_metrics = common.get("commercial")
    if commercial_metrics is None:
        commercial_metrics = await live_business_metrics(session, now=as_of)
    weekly_snapshots = common.get("weekly_snapshots")
    if weekly_snapshots is None:
        weekly_snapshots = list((await session.scalars(
            select(WeeklyBusinessSnapshot).order_by(WeeklyBusinessSnapshot.week_start.desc()).limit(16)
        )).all())
    product_metrics = await product_dashboard_metrics(session, as_of=as_of, since=since, history_rows=history_rows, common=common)
    return {
        "as_of": as_of.isoformat(),
        "period_start": since.isoformat(),
        "period_end": as_of.isoformat(),
        "weekly_start": (as_of - timedelta(days=7)).isoformat(),
        **product_metrics,
        "range_days": days,
        "owners": {"total": owners_total, "new": owners_new, "active": owners_active},
        "business_active": business_active,
        "infrastructure": {"bots": bot_count, "channels": channel_count, "contacts": contact_count},
        "deliveries": deliveries,
        "payments": {"count": int(paid[0]), "rub": str(paid[1])},
        "commercial": {
            key: str(value) if isinstance(value, Decimal) else value
            for key, value in commercial_metrics.items()
        },
        "weekly_snapshots": [
            {
                "week_start": str(row.week_start),
                "calculation_price_rub": str(row.calculation_price_rub),
                "active_paid_clients": row.active_paid_clients,
                "first_paid_30d": row.first_paid_30d,
                "churned_7d": row.churned_7d,
                "weekly_revenue_run_rate_rub": str(row.weekly_revenue_run_rate_rub),
            }
            for row in reversed(weekly_snapshots)
        ],
        "series": {
            "owners": [{"date": str(day), "value": int(value)} for day, value in owner_series],
            "deliveries": [
                {"date": str(day), **values} for day, values in sorted(series.items())
            ],
            "payments": [{"date": str(day), "rub": str(value)} for day, value in payment_series],
        },
    }




def ad_operation_condition() -> ColumnElement[bool]:
    # Advertising is the final suffix of a flow. The existing FK anchors its first call;
    # old single-call advertisements retain exactly the same membership.
    first = aliased(DeliveryOperation)
    first_position = (select(first.position).where(first.id == AdImpression.operation_id)
                      .correlate(AdImpression).scalar_subquery())
    return and_(AdImpression.flow_delivery_id == DeliveryOperation.flow_delivery_id,
                DeliveryOperation.position >= first_position)


def advertising_delivery_status(period: ColumnElement[bool]) -> tuple[Any, Any]:
    priorities = ("failed", "cancelled", "processing", "retry", "scheduled", "sent")
    calls = (select(AdImpression.id.label("impression_id"),
        func.min(case(*[(DeliveryOperation.status == value, i) for i, value in enumerate(priorities)],
                      else_=4)).label("priority"))
        .join(DeliveryOperation, ad_operation_condition()).where(
            period, AdImpression.status.notin_(("sent", "failed", "cancelled")))
        .group_by(AdImpression.id).subquery())
    delivery_status = case((AdImpression.status.in_(("sent", "failed", "cancelled")), AdImpression.status),
        *[(calls.c.priority == i, value) for i, value in enumerate(priorities)], else_=AdImpression.status)
    return calls, delivery_status
