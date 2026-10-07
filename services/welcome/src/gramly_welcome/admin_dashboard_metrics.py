"""Product-facing admin aggregates. No contact identities leave this module."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, case, exists, func, or_, select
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
    DeliveryOperation,
    FlowDelivery,
    ManagedBot,
    Owner,
    Payment,
    Plan,
    SubscriberChallenge,
    Subscription,
    WeeklyBusinessSnapshot,
)


def high_activity_owner_ids(as_of: datetime) -> Select[tuple[int]]:
    weekly_owner_contacts = (
        select(ManagedBot.owner_id.label("owner_id"), Contact.telegram_id.label("telegram_id"))
        .join(ManagedBot, ManagedBot.id == Contact.bot_id)
        .where(
            *reachable_contacts(), Contact.personal_dialog_started_at >= as_of - timedelta(days=7),
            Contact.personal_dialog_started_at < as_of,
        )
        .distinct()
        .subquery()
    )
    return (
        select(weekly_owner_contacts.c.owner_id)
        .group_by(weekly_owner_contacts.c.owner_id)
        .having(func.count() >= 100)
    )


async def product_dashboard_metrics(
    session: AsyncSession, *, as_of: datetime, since: datetime
) -> dict[str, object]:
    week_since = as_of - timedelta(days=7)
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

    high_activity = int(
        await session.scalar(
            select(func.count()).select_from(high_activity_owner_ids(as_of).subquery())
        ) or 0
    )
    audience = (
        await session.execute(
            select(
                func.count(Contact.id),
                func.count(func.distinct(Contact.telegram_id)),
            )
            .join(ManagedBot, ManagedBot.id == Contact.bot_id)
            .where(*reachable_contacts())
        )
    ).one()
    all_contacts = int(await session.scalar(select(func.count(Contact.id))) or 0)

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

    # These are current owner milestones, not a reconstructed historical cohort.
    owner_total = int(await session.scalar(select(func.count(Owner.id))) or 0)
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
    published_version = aliased(ContentFlowVersion)
    # Existence is an owner milestone; do not enumerate their entire delivery history.
    with_delivery = int(
        await session.scalar(
            select(func.count(func.distinct(ManagedBot.owner_id))).where(
                ManagedBot.is_active.is_(True),
                exists(
                    select(FlowDelivery.id)
                    .join(Channel, Channel.id == FlowDelivery.channel_id)
                    .join(ContentFlowVersion, ContentFlowVersion.id == FlowDelivery.version_id)
                    .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
                    .join(published_version, published_version.flow_id == ContentFlow.id)
                    .where(
                        FlowDelivery.bot_id == ManagedBot.id, Channel.is_active.is_(True),
                        FlowDelivery.status == "completed", ContentFlow.is_active.is_(True),
                        published_version.status == "published", ContentFlow.kind == "welcome",
                    )
                    .correlate(ManagedBot)
                ),
            )
        ) or 0
    )
    delivery_rows = (
        await session.execute(
            select(FlowDelivery.status, func.count(FlowDelivery.id))
            .join(ContentFlowVersion, ContentFlowVersion.id == FlowDelivery.version_id)
            .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
            .where(
                FlowDelivery.created_at >= since, FlowDelivery.created_at < as_of,
                ContentFlow.kind == "welcome",
            )
            .group_by(FlowDelivery.status)
        )
    ).all()
    delivery_counts = {str(status): int(count) for status, count in delivery_rows}
    expired = int(
        await session.scalar(
            select(func.count(func.distinct(DeliveryOperation.flow_delivery_id)))
            .join(FlowDelivery, FlowDelivery.id == DeliveryOperation.flow_delivery_id)
            .join(ContentFlowVersion, ContentFlowVersion.id == FlowDelivery.version_id)
            .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
            .where(
                FlowDelivery.created_at >= since, FlowDelivery.created_at < as_of,
                DeliveryOperation.error == "join_request_window_expired",
                ContentFlow.kind == "welcome",
            )
        ) or 0
    )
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
        "bots": {"active": bot_counts.get(True, 0), "inactive": bot_counts.get(False, 0)},
        "owners_with_bots": owners_with_bots,
        "high_activity_owners": {"count": high_activity, "threshold": 100, "window_start": week_since.isoformat()},
        "audience": {"unique_people": int(audience[1]), "bot_subscriptions": int(audience[0]), "all_contacts": all_contacts},
        "payment_metrics": {
            "paid_count": int(paid[0]), "gross_rub": str(gross), "paying_owners": int(paid[2]),
            "refund_count": int(refunded[0]), "refund_rub": str(refund_amount), "net_rub": str(gross - refund_amount),
            "by_provider": {str(provider): {"count": int(count), "gross_rub": str(amount)} for provider, count, amount in providers},
        },
        "activation_funnel": {
            "owners": owner_total, "with_bot": owners_with_bots, "with_channel": with_channel,
            "with_published_welcome": with_published, "with_completed_delivery": with_delivery,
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
) -> dict[str, object]:
    days = max(7, min(days, 90))
    as_of = datetime.now(UTC)
    since = as_of - timedelta(days=days)
    owners_total = int(await session.scalar(select(func.count(Owner.id))) or 0)
    owners_new = int(await session.scalar(select(func.count(Owner.id)).where(Owner.created_at >= since)) or 0)
    owners_active = int(
        await session.scalar(select(func.count(Owner.id)).where(Owner.last_seen_at >= since)) or 0
    )
    business_active = int(
        await session.scalar(
            select(func.count(Subscription.id))
            .join(Plan, Plan.id == Subscription.plan_id)
            .where(
                Plan.slug == "business",
                Subscription.status == "active",
                or_(Subscription.ends_at.is_(None), Subscription.ends_at > datetime.now(UTC)),
            )
        )
        or 0
    )
    bot_count = int(
        await session.scalar(select(func.count(ManagedBot.id)).where(ManagedBot.is_active.is_(True))) or 0
    )
    channel_count = int(
        await session.scalar(select(func.count(Channel.id)).where(Channel.is_active.is_(True))) or 0
    )
    contact_count = int(await session.scalar(select(func.count(Contact.id))) or 0)
    delivery_rows = (
        await session.execute(
            select(FlowDelivery.status, func.count(FlowDelivery.id))
            .where(FlowDelivery.created_at >= since)
            .group_by(FlowDelivery.status)
        )
    ).all()
    deliveries = {str(status): int(count) for status, count in delivery_rows}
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
    delivery_series = (
        await session.execute(
            select(
                func.date(FlowDelivery.created_at),
                func.count(FlowDelivery.id),
                func.sum(case((FlowDelivery.status.in_(("failed", "partial", "unreachable")), 1), else_=0)),
            )
            .where(FlowDelivery.created_at >= since)
            .group_by(func.date(FlowDelivery.created_at))
            .order_by(func.date(FlowDelivery.created_at))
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
    commercial_metrics = await live_business_metrics(session)
    weekly_snapshots = list(
        (
            await session.scalars(
                select(WeeklyBusinessSnapshot)
                .order_by(WeeklyBusinessSnapshot.week_start.desc())
                .limit(16)
            )
        ).all()
    )
    product_metrics = await product_dashboard_metrics(session, as_of=as_of, since=since)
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
                {"date": str(day), "total": int(total), "failed": int(failed or 0)}
                for day, total, failed in delivery_series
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

