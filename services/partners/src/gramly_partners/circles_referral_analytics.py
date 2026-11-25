"""Incremental referral snapshots within the existing collector's SQL/time budget."""
from collections import Counter
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .circles_referral_models import (
    ReferralDay,
    ReferralEntry,
    ReferralParticipant,
    ReferralSale,
    ReferralTotal,
)
from .models import utcnow

MOSCOW = ZoneInfo("Europe/Moscow")


async def financial_fact(session, ident):
    row = await session.get(ReferralEntry, int(ident), with_for_update=True)
    if row is None or row.reported_at:
        return
    day = row.at.astimezone(MOSCOW).date()
    daily = await session.get(ReferralDay, (row.is_test, day))
    total = await session.get(ReferralTotal, row.is_test)
    if daily is None:
        daily = ReferralDay(is_test=row.is_test, day=day, metrics={})
        session.add(daily)
    if total is None:
        total = ReferralTotal(is_test=row.is_test, metrics={})
        session.add(total)
    for target in (daily, total):
        values = Counter(target.metrics)
        values.update(row.metrics)
        target.metrics = dict(values)
    participant = None
    if row.kind == "joined":
        participant = await session.get(ReferralParticipant, row.customer_id)
        cohort_key = "cohort_invited"
    elif row.kind == "commission" and row.metrics.get("first_payers"):
        sale = await session.get(ReferralSale, row.order_id)
        participant = await session.get(ReferralParticipant, sale.customer_id)
        cohort_key = "cohort_paid"
        if participant:
            if participant.first_paid_at is not None:
                participant = None
            else:
                participant.first_paid_at = sale.paid_at
                if sale.paid_at > participant.joined_at + timedelta(days=7):
                    participant = None
    if participant:
        cohort_day = participant.joined_at.astimezone(MOSCOW).date()
        cohort = daily if cohort_day == day else await session.get(ReferralDay, (row.is_test, cohort_day))
        if cohort is None:
            cohort = ReferralDay(is_test=row.is_test, day=cohort_day, metrics={})
            session.add(cohort)
        cohort.metrics = {**cohort.metrics, cohort_key: cohort.metrics.get(cohort_key, 0) + 1}
    total.source_at = row.at if total.source_at is None else max(total.source_at, row.at)
    row.reported_at = utcnow()


async def report(session, days, is_test, now):
    since = now.astimezone(MOSCOW).date() - timedelta(days=days - 1)
    rows = list(await session.scalars(select(ReferralDay).where(ReferralDay.is_test == is_test,
        ReferralDay.day >= since, ReferralDay.day <= now.astimezone(MOSCOW).date()).order_by(ReferralDay.day).limit(90)))
    total = await session.get(ReferralTotal, is_test)
    waiting = await session.scalar(select(ReferralSale.order_id).where(ReferralSale.is_test == is_test,
        ReferralSale.stage == "valuation").limit(1))
    return period_report({"total": dict(total.metrics) if total else {},
        "series": [{"date": r.day.isoformat(), **r.metrics} for r in rows],
        "valuation_pending": waiting is not None, "source_at": total.source_at.isoformat() if total else None}, days, now)


def period_report(data, days, now):
    since = (now.astimezone(MOSCOW).date() - timedelta(days=days - 1)).isoformat()
    rows = [r for r in data["series"] if r["date"] >= since]
    metrics = Counter()
    for row in rows:
        metrics.update({key: value for key, value in row.items() if key != "date"})
    aggregate = data["total"]
    mature = [r for r in rows if r["date"] < (now.astimezone(MOSCOW).date() - timedelta(days=7)).isoformat()]
    denominator = sum(r.get("cohort_invited", 0) for r in mature)
    numerator = sum(r.get("cohort_paid", 0) for r in mature)
    return {**data, "period": dict(metrics), "series": rows,
        "conversion": {"numerator": numerator, "denominator": denominator,
            "percent": str(round(100 * numerator / denominator, 2)) if denominator and not data["valuation_pending"] else None},
        "result_after_known_costs_micro": metrics.get("gramly_micro", 0) - metrics.get("merchant_fee_micro", 0) - metrics.get("network_fee_micro", 0),
        "costs_complete": metrics.get("valuations", 0) > 0 and metrics.get("fees_unknown", 0) == 0,
        "liabilities_micro": aggregate.get("liability", 0), "debt_micro": aggregate.get("debt", 0),
        "reserved_micro": aggregate.get("reserved", 0), "paid_micro": aggregate.get("paid", 0)}
