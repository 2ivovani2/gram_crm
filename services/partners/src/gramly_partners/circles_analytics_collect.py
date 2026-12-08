"""Bounded incremental rollups; HTTP readers never invoke this collector."""
import asyncio
import logging
import traceback
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal
from time import monotonic
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import delete, distinct, func, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError

from .circles_analytics import parse_time
from .circles_analytics_models import (
    AnalyticsContentDay,
    AnalyticsDay,
    AnalyticsDirty,
    AnalyticsEvent,
    AnalyticsFinance,
    AnalyticsFinanceChange,
    AnalyticsFinanceTotal,
    AnalyticsOpenDay,
    AnalyticsPerson,
    AnalyticsSlice,
)
from .circles_models import Author, Category, Clip, ClipAccess, Customer, Order
from .circles_payment_analytics import payment_status
from .config import get_settings
from .db import build_session_factory
from .maintenance import ReportSnapshot
from .models import IdempotencyRecord, utcnow
from .services import usd

MOSCOW = ZoneInfo("Europe/Moscow")
PROM = "http://kube-prometheus-stack-prometheus.observability:9090/api/v1"
logger = logging.getLogger(__name__)


async def limits(session):
    # Derived aggregates and their cursor commit atomically; source operations stay durable.
    # Allow bounded Python aggregation between queries on the CPU-limited collector.
    await session.execute(text("""SELECT set_config('synchronous_commit', 'off', true), set_config('statement_timeout', '500ms', true),
        set_config('lock_timeout', '50ms', true), set_config('idle_in_transaction_session_timeout', '5s', true),
        set_config('max_parallel_workers_per_gather', '0', true), set_config('work_mem', '4MB', true)"""))


async def save(session, key, payload, now):
    await session.execute(insert(ReportSnapshot).values(key=key, parameters={}, payload=payload, collected_at=now, retry_after=now)
        .on_conflict_do_update(index_elements=[ReportSnapshot.key], set_={"payload": payload, "collected_at": now}))


async def catalogue_data(session):
    authors = (await session.execute(select(func.count(), func.count().filter(Author.published)).select_from(Author))).one()
    live = Clip.published_at.is_not(None) & Clip.archived_at.is_(None)
    clips = (await session.execute(select(func.count(), func.count().filter(live & Author.published),
        func.count().filter(Clip.archived_at.is_not(None)),
        func.count().filter(Clip.published_at.is_(None) & Clip.archived_at.is_(None)),
        func.count().filter(live & ~Author.published)).select_from(Clip).join(Author))).one()
    return {"authors": {"total": authors[0], "active": authors[1], "inactive": authors[0] - authors[1]},
        "clips": {"total": clips[0], "active": clips[1], "inactive": clips[0] - clips[1],
                  "archived": clips[2], "draft": clips[3], "hidden_author": clips[4]},
        "categories": await session.scalar(select(func.count()).select_from(Category))}


async def reaction_data(session, is_test, *, publish_trial=False):
    rows = (await session.execute(select(ClipAccess.clip_id, ClipAccess.reaction).join(Customer)
        .where(Customer.is_test == is_test, ClipAccess.reaction != 0).limit(50_001))).all()
    if len(rows) > 50_000:
        raise ValueError("analytics_reaction_working_set_limit")
    counts = defaultdict(Counter)
    for clip, reaction in rows:
        counts[clip]["likes" if reaction == 1 else "dislikes"] += 1
    if publish_trial:
        from .circles_trial import publish_rank
        await publish_rank(session, is_test, counts)
    top = sorted(counts, key=lambda clip: (-counts[clip]["likes"], -sum(counts[clip].values()), clip))[:20]
    labels = {clip: (title, author) for clip, title, author in (await session.execute(
        select(Clip.id, Clip.title, Author.name).join(Author).where(Clip.id.in_(top)))).all()} if top else {}
    return {"likes": sum(c["likes"] for c in counts.values()), "dislikes": sum(c["dislikes"] for c in counts.values()),
        "rated_clips": len(counts), "clips": [{"id": clip, "title": labels.get(clip, ("", ""))[0], "author": labels.get(clip, ("", ""))[1],
            "likes": counts[clip]["likes"], "dislikes": counts[clip]["dislikes"]} for clip in top]}


async def roll_events(session, now):
    rows = list(await session.scalars(select(AnalyticsEvent).where(AnalyticsEvent.processed_at.is_(None), AnalyticsEvent.at <= now)
                                     .order_by(AnalyticsEvent.at, AnalyticsEvent.id).limit(500)))
    if not rows:
        return 0
    ids = {r.customer_id for r in rows}
    people = {r.customer_id: r for r in await session.scalars(select(AnalyticsPerson).where(AnalyticsPerson.customer_id.in_(ids)))}
    keys = {(r.at.astimezone(MOSCOW).date(), r.customer_id) for r in rows}
    days = {(r.day, r.customer_id): r for r in await session.scalars(select(AnalyticsDay).where(
        tuple_(AnalyticsDay.day, AnalyticsDay.customer_id).in_(keys)))}
    clips = {r.data.get("clip_id") for r in rows if type(r.data.get("clip_id")) is int and r.data["clip_id"] > 0}
    catalogue = {c.id: (c.author_id, gender) for c, gender in (await session.execute(
        select(Clip, Author.gender).join(Author).where(Clip.id.in_(clips)))).all()} if clips else {}
    content_keys = {(r.at.astimezone(MOSCOW).date(), r.is_test, r.data.get("clip_id")) for r in rows
                    if r.data.get("clip_id") in catalogue}
    contents = {(r.day, r.is_test, r.clip_id): r for r in await session.scalars(select(AnalyticsContentDay).where(
        tuple_(AnalyticsContentDay.day, AnalyticsContentDay.is_test, AnalyticsContentDay.clip_id).in_(content_keys)))} if content_keys else {}
    firsts_changed = set()
    activity_days = defaultdict(set)
    for row in rows:
        day = row.at.astimezone(MOSCOW).date()
        if row.kind == "active":
            activity_days[row.customer_id].add(day)
        person = people.get(row.customer_id)
        if person is None:
            person = AnalyticsPerson(customer_id=row.customer_id, is_test=row.is_test, observed_at=row.at, firsts={})
            people[row.customer_id] = person
            session.add(person)
        if row.kind == "new":
            person.first_seen = min(person.first_seen, row.at) if person.first_seen else row.at
        first = parse_time(person.firsts.get(row.kind))
        if first is None or row.at < first:
            person.firsts = {**person.firsts, row.kind: row.at.isoformat()}
        from .circles_workspace import CUTOVER
        if row.at >= CUTOVER:
            first = parse_time(person.firsts.get("workspace_" + row.kind))
            if first is None or row.at < first:
                person.firsts = {**person.firsts, "workspace_" + row.kind: row.at.isoformat()}
                if row.kind in {"new", "trial_delivery", "shop"}:
                    firsts_changed.add(row.customer_id)
        key = (day, row.customer_id)
        activity = days.get(key)
        if activity is None:
            activity = AnalyticsDay(day=day, customer_id=row.customer_id, is_test=row.is_test, counts={})
            days[key] = activity
            session.add(activity)
        counts = Counter(activity.counts)
        counts[row.kind] += 1
        if row.kind == "method":
            counts["method_" + str(row.data.get("method"))] += 1
        activity.counts = dict(counts)
        clip_id = row.data.get("clip_id")
        if clip_id in catalogue:
            key = (day, row.is_test, clip_id)
            item = contents.get(key)
            if item is None:
                author, category = catalogue[clip_id]
                item = AnalyticsContentDay(day=day, is_test=row.is_test, clip_id=clip_id,
                                           author_id=author, category=category, counts={})
                contents[key] = item
                session.add(item)
            item.counts = {**item.counts, row.kind: item.counts.get(row.kind, 0) + 1}
    openings = {}
    for row in rows:
        clip_id = row.data.get("clip_id")
        if row.kind == "view" and clip_id in catalogue:
            author, category = catalogue[clip_id]
            day = row.at.astimezone(MOSCOW).date()
            openings[day, row.customer_id, clip_id] = dict(day=day, customer_id=row.customer_id, clip_id=clip_id,
                                                        is_test=row.is_test, author_id=author, category=category)
    if openings:
        await session.execute(insert(AnalyticsOpenDay).values(list(openings.values())).on_conflict_do_nothing())
    from .circles_engagement_analytics import record_events
    await record_events(session, rows, now)
    from .circles_promotions import behavior
    await behavior(session, rows)
    await session.execute(update(AnalyticsEvent).where(AnalyticsEvent.id.in_([row.id for row in rows]))
        .values(processed_at=now), execution_options={"synchronize_session": "fetch"})
    from .circles_workspace import dirty
    await dirty(session, ids, {(r.is_test, r.at.astimezone(MOSCOW).date()) for r in rows},
                activity_days=activity_days, firsts_changed=firsts_changed)
    return len(rows)


async def financial_fact(session, kind, source):
    if kind == "referral":
        from .circles_referral_analytics import financial_fact as referral_fact
        await referral_fact(session, source)
        from .circles_referral_models import ReferralEntry
        from .circles_workspace import dirty
        entry = await session.get(ReferralEntry, int(source))
        if entry:
            customers = set()
            dates = {(entry.is_test, entry.at.astimezone(MOSCOW).date())}
            if entry.order_id:
                order = await session.get(Order, entry.order_id)
                if order:
                    customers.add(order.customer_id)
                    dates.update((order.is_test, at.astimezone(MOSCOW).date()) for at in (order.created_at, order.paid_at) if at)
                    promotion = (order.purchase or {}).get("promotion")
                    if promotion:
                        from .circles_promotions import record
                        fields = {k:v for k,v in entry.metrics.items() if k in {
                            "commission_micro", "gramly_micro", "merchant_fee_micro", "fees_unknown", "valuations", "refund_micro"}}
                        if fields:
                            await record(session, promotion["id"], f"referral:{entry.id}", fields, at=entry.at)
            await dirty(session, customers, dates)
        return
    if kind == "order":
        row = await session.get(Order, source)
        if row is None:
            return
        values = dict(id="order:" + row.id, customer_id=row.customer_id, is_test=row.is_test,
            provider=row.provider, kind=row.kind, status=row.status, units=row.units,
            usd_cents=row.price_cents or 0, stars=row.stars_amount or 0, created_at=row.created_at, paid_at=row.paid_at,
            payment_status=row.status, confirmed_at=None)
        values.update(rub_cents=0, method="stars" if row.provider == "telegram_stars" else "crypto",
                      currency="XTR" if row.provider == "telegram_stars" else "USD",
                      charged_amount=None, merchant_amount=None, merchant_currency=None,
                      invoice_created=row.provider_invoice_id is not None)
        if row.provider == "hosted":
            from .gateway_models import GatewayCheckout
            gateway = await session.scalar(select(GatewayCheckout).where(
                GatewayCheckout.target_kind == "circles", GatewayCheckout.target_id == row.id).limit(1))
            values.update(usd_cents=row.gateway_amount if row.gateway_currency == "USD" else 0,
                          rub_cents=row.gateway_amount if row.gateway_currency == "RUB" else 0,
                          method=row.gateway_method, currency=row.gateway_currency)
            if gateway:
                evidence = GatewayCheckout.__table__.metadata.tables["gramly_gateway_event"]
                events = {r["status"]: r for r in (await session.execute(select(
                    evidence.c.status, evidence.c.observed_at, evidence.c.source_paid_at).where(
                    evidence.c.checkout_id == gateway.id, evidence.c.status.in_(("paid", "refunded"))).limit(2))).mappings()}
                state = "refunded" if "refunded" in events else "paid" if "paid" in events else gateway.status
                values.update(provider=gateway.provider or "hosted", charged_amount=gateway.charged_amount,
                              merchant_amount=gateway.merchant_amount, merchant_currency=gateway.merchant_currency,
                              invoice_created=gateway.external_id is not None, payment_status=state,
                              paid_at=gateway.paid_at or next((r["source_paid_at"] for r in events.values() if r["source_paid_at"]), None),
                              confirmed_at=events["paid"]["observed_at"] if "paid" in events else None)
                if row.last_error_code == "refund_access_review":
                    values["status"] = "review"
    else:
        scope, key = source.split("/", 1)
        row = await session.get(IdempotencyRecord, (scope, key))
        if row is None or not row.response:
            return
        response = row.response
        values = dict(id="grant:" + source, customer_id=int(scope.rsplit(":", 1)[1]), is_test=":test:" in scope,
            provider="manual_sbp", kind="views", status="granted", units=response["units"],
            usd_cents=0, stars=0, rub_cents=0, method=None, currency=None, invoice_created=False,
            charged_amount=None, merchant_amount=None, merchant_currency=None, created_at=row.created_at, paid_at=None,
            payment_status=None, confirmed_at=None)
    previous = await session.get(AnalyticsFinance, values["id"])
    from .circles_workspace import dirty
    dates = {(values["is_test"], at.astimezone(MOSCOW).date()) for at in (values["created_at"], values["paid_at"],
        previous.created_at if previous else None, previous.paid_at if previous else None) if at}
    await dirty(session, {values["customer_id"]}, dates)
    if values["provider"] != "manual_sbp":
        total = await session.get(AnalyticsFinanceTotal, (values["is_test"], values["kind"], values["units"]))
        if total is None:
            total = AnalyticsFinanceTotal(is_test=values["is_test"], kind=values["kind"], units=values["units"], paid=0, usd_cents=0, stars=0, rub_cents=0, review=0)
            session.add(total)
        for sign, state, review, usd, stars, rub in (
            (-1, payment_status(previous), previous.status in {"review", "invoice_unknown"}, previous.usd_cents, previous.stars, previous.rub_cents) if previous else (0, "", False, 0, 0, 0),
            (1, values["payment_status"], values["status"] in {"review", "invoice_unknown"}, values["usd_cents"], values["stars"], values["rub_cents"])):
            if state == "paid":
                total.paid += sign
                total.usd_cents += sign * usd
                total.stars += sign * stars
                total.rub_cents += sign * rub
            if review:
                total.review += sign
    await session.execute(insert(AnalyticsFinance).values(**values).on_conflict_do_update(
        index_elements=[AnalyticsFinance.id], set_={k: v for k, v in values.items() if k != "id"}))
    from .circles_engagement_analytics import record_finance
    await record_finance(session, values)
    if values["payment_status"] in {"paid", "refunded"} and values["paid_at"]:
        person = await session.get(AnalyticsPerson, values["customer_id"])
        if person is None:
            person = AnalyticsPerson(customer_id=values["customer_id"], is_test=values["is_test"],
                                     observed_at=values["created_at"], firsts={})
            session.add(person)
        first = parse_time(person.firsts.get("paid"))
        if first is None or values["paid_at"] < first:
            person.firsts = {**person.firsts, "paid": values["paid_at"].isoformat()}


async def roll_finance(session, now):
    changes = list(await session.scalars(select(AnalyticsFinanceChange).order_by(AnalyticsFinanceChange.id).limit(100)))
    for kind, source in {(r.kind, r.source) for r in changes}:
        await financial_fact(session, kind, source)
    if changes:
        await session.execute(delete(AnalyticsFinanceChange).where(AnalyticsFinanceChange.id.in_([r.id for r in changes])))
    state = await session.get(ReportSnapshot, "circles:finance:backfill")
    cursor = dict(state.payload) if state and state.payload else {}
    if not cursor.get("orders_done"):
        orders = list(await session.scalars(select(Order).where(Order.id > cursor.get("order", "")).order_by(Order.id).limit(100)))
        for row in orders:
            await financial_fact(session, "order", row.id)
        if orders:
            cursor["order"] = orders[-1].id
        cursor["orders_done"] = len(orders) < 100
    if not cursor.get("grants_done"):
        query = select(IdempotencyRecord).where(IdempotencyRecord.scope >= "circles:grant:", IdempotencyRecord.scope < "circles:grant;",
            tuple_(IdempotencyRecord.scope, IdempotencyRecord.key) > (cursor.get("scope", ""), cursor.get("key", "")))
        grants = list(await session.scalars(query.order_by(IdempotencyRecord.scope, IdempotencyRecord.key).limit(100)))
        for row in grants:
            await financial_fact(session, "grant", row.scope + "/" + row.key)
        if grants:
            cursor["scope"], cursor["key"] = grants[-1].scope, grants[-1].key
        cursor["grants_done"] = len(grants) < 100
    await save(session, "circles:finance:backfill", cursor, now)


async def publish_purchase_summary(session, financial_state, now):
    totals = list(await session.scalars(select(AnalyticsFinanceTotal).limit(1000)))
    for realm in (False, True):
        rows = [r for r in totals if r.is_test == realm]
        summary = {"paid": sum(r.paid for r in rows), "revenue_usd": usd(sum(r.usd_cents for r in rows)),
            "revenue_stars": sum(r.stars for r in rows), "revenue_rub": usd(sum(r.rub_cents for r in rows)), "review": sum(r.review for r in rows),
            "summary_state": financial_state if len(totals) < 1000 else "partial",
            "popular": [{"kind": r.kind, "units": r.units, "orders": r.paid,
                         "revenue_usd": usd(r.usd_cents), "revenue_stars": r.stars}
                        for r in sorted(rows, key=lambda r: r.paid, reverse=True)[:30] if r.paid]}
        await save(session, f"circles:purchase:summary:{int(realm)}", summary, now)


def rate(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "percent": round(100 * numerator / denominator, 1) if denominator else None}


async def report_rows(session, query, budget):
    # shortcut: cap report working sets; add global daily rollups if this ceiling is reached.
    rows = list(await session.scalars(query.limit(max(0, 50_000 - budget[0]) + 1)))
    budget[0] += len(rows)
    if budget[0] > 50_000:
        raise ValueError("analytics_report_working_set_limit")
    return rows


def trial_conversion(people, finance, now):
    """Mature observed policy cohorts only; missing behavior is not reconstructed."""
    orders = defaultdict(list)
    for row in finance:
        if row.provider != "manual_sbp":
            orders[row.customer_id].append(row)
    result = []
    for hours in (24, 168):
        cohort = [p for p in people if p.first_seen and p.firsts.get("trial_policy")
                  and p.first_seen + timedelta(hours=hours) <= now]
        counts = Counter(new=len(cohort))
        money = Counter()
        refunds = blocks = 0
        for person in cohort:
            beginning, end = person.first_seen, person.first_seen + timedelta(hours=hours)
            cursor = beginning
            for kind in ("trial_delivery", "trial_offer", "trial_cta", "invoice", "paid"):
                if kind == "invoice":
                    dates = [r.created_at for r in orders[person.customer_id] if r.invoice_created]
                elif kind == "paid":
                    first_paid = min((r.paid_at for r in orders[person.customer_id]
                                      if r.paid_at and payment_status(r) in {"paid", "refunded"}), default=None)
                    dates = [first_paid] if first_paid else []
                else:
                    dates = [at] if (at := parse_time(person.firsts.get(kind))) else []
                at = min((at for at in dates if cursor <= at < end), default=None)
                if at is None:
                    break
                counts[kind] += 1
                cursor = at
            blocked = parse_time(person.firsts.get("blocked"))
            blocks += bool(blocked and beginning <= blocked < end)
            for row in orders[person.customer_id]:
                if row.paid_at and beginning <= row.paid_at < end and payment_status(row) in {"paid", "refunded"}:
                    if payment_status(row) == "refunded":
                        refunds += 1
                    else:
                        money.update(usd_cents=row.usd_cents, rub_cents=row.rub_cents, stars=row.stars)
        result.append({"hours": hours, "cohort": len(cohort),
            "funnel": [{"key": kind, "users": counts[kind]} for kind in
                       ("new", "trial_delivery", "trial_offer", "trial_cta", "invoice", "paid")],
            "revenue_per_new": {kind: str(Decimal(money[kind]) / len(cohort)) if cohort else None
                                for kind in ("rub_cents", "usd_cents", "stars")},
            "refunded_orders": refunds, "blocked_users": blocks})
    return result


def conversion_results(people, finance, now):
    """Versioned observed new users; payment conversion is independent of the chosen CTA."""
    people = [p for p in people if p.first_seen and parse_time(p.firsts.get("conversion_v2")) == p.first_seen]
    orders = defaultdict(list)
    for row in finance:
        if row.provider != "manual_sbp":
            orders[row.customer_id].append(row)
    result = []
    stages = ("trial_delivery", "trial_offer", "trial_views_cta", "trial_cta", "shop", "method",
              "trial_like", "trial_dislike", "blocked")
    for hours in (24, 168):
        cohort = [p for p in people if p.first_seen + timedelta(hours=hours) <= now]
        counts = Counter(new=len(cohort))
        money = Counter()
        repeats = refunds = 0
        for person in cohort:
            start, end = person.first_seen, person.first_seen + timedelta(hours=hours)
            for kind in stages:
                at = parse_time(person.firsts.get(kind))
                counts[kind] += bool(at and start <= at < end)
            rows = orders[person.customer_id]
            counts["invoice"] += any(r.invoice_created and start <= r.created_at < end for r in rows)
            paid = [r for r in rows if r.paid_at and start <= r.paid_at < end
                    and payment_status(r) in {"paid", "refunded"}]
            counts["paid"] += bool(paid)
            repeats += len(paid) >= 2
            for row in paid:
                if payment_status(row) == "refunded":
                    refunds += 1
                else:
                    money.update(usd_cents=row.usd_cents, rub_cents=row.rub_cents, stars=row.stars)
        result.append({"hours": hours, "cohort": len(cohort), "immature": len(people) - len(cohort),
            "purchase_conversion": rate(counts["paid"], len(cohort)),
            "repeat_purchase_conversion": rate(repeats, len(cohort)),
            "stages": [{"key": kind, "users": counts[kind]} for kind in ("new", *stages, "invoice", "paid")],
            "revenue_per_new": {kind: str(Decimal(money[kind]) / len(cohort)) if cohort else None
                                for kind in ("rub_cents", "usd_cents", "stars")}, "refunded_orders": refunds})
    return {"version": 2, "tracking_since": min((p.first_seen.isoformat() for p in people), default=None), "cohorts": result}


async def product_inputs(session, days, is_test, now):
    budget = [0]
    end_day = now.astimezone(MOSCOW).date() + timedelta(days=1)
    start_day = end_day - timedelta(days=days)
    previous_day = start_day - timedelta(days=days)
    previous = datetime.combine(previous_day, time.min, MOSCOW)
    # The only range scans are bounded analytics tables, never message payloads or live ledgers.
    activity_query = select(AnalyticsDay).where(AnalyticsDay.is_test == is_test,
        AnalyticsDay.day >= previous_day, AnalyticsDay.day < end_day)
    finance_query = select(AnalyticsFinance).where(AnalyticsFinance.is_test == is_test,
        (AnalyticsFinance.created_at >= previous) | (AnalyticsFinance.paid_at >= previous))
    activity = await report_rows(session, activity_query, budget)
    finance = await report_rows(session, finance_query, budget)
    observed = activity_query.with_only_columns(AnalyticsDay.customer_id).union(finance_query.with_only_columns(AnalyticsFinance.customer_id))
    people = await report_rows(session, select(AnalyticsPerson).where(AnalyticsPerson.is_test == is_test,
        (AnalyticsPerson.first_seen >= previous) | AnalyticsPerson.customer_id.in_(observed)), budget)
    content = await report_rows(session, select(AnalyticsContentDay).where(AnalyticsContentDay.is_test == is_test,
        AnalyticsContentDay.day >= start_day, AnalyticsContentDay.day < end_day), budget)
    return activity, finance, people, content


async def product_data(session, days, is_test, now, prepared=None):
    end_day = now.astimezone(MOSCOW).date() + timedelta(days=1)
    start_day = end_day - timedelta(days=days)
    previous_day = start_day - timedelta(days=days)
    start = datetime.combine(start_day, time.min, MOSCOW)
    previous = datetime.combine(previous_day, time.min, MOSCOW)
    activity, finance, people, content = prepared if prepared is not None else await product_inputs(session, days, is_test, now)
    activity = [r for r in activity if previous_day <= r.day < end_day]
    finance = [r for r in finance if r.created_at >= previous or r.paid_at and r.paid_at >= previous]
    observed = {r.customer_id for r in (*activity, *finance)}
    people = [r for r in people if r.first_seen and r.first_seen >= previous or r.customer_id in observed]
    content = [r for r in content if start_day <= r.day < end_day]
    budget = [sum(map(len, (activity, finance, people, content)))]
    current = [r for r in activity if r.day >= start_day]
    active_days = defaultdict(set)
    for row in activity:
        if row.counts.get("active"):
            active_days[row.customer_id].add(row.day)
    totals = Counter()
    series = defaultdict(Counter)
    for row in current:
        totals.update(row.counts)
        series[row.day.isoformat()].update(row.counts)
    paid = [r for r in finance if payment_status(r) in {"paid", "refunded"} and r.paid_at and start <= r.paid_at <= now]
    net = [r for r in paid if payment_status(r) == "paid"]
    grants = [r for r in finance if r.provider == "manual_sbp" and start <= r.created_at <= now]
    payers = Counter(r.customer_id for r in paid)
    cohort_people = [p for p in people if p.first_seen and start <= p.first_seen <= now]
    cohorts = []
    cohort_members = defaultdict(list)
    for person in cohort_people:
        cohort_members[person.first_seen.astimezone(MOSCOW).date()].append(person)
    for day, members in sorted(cohort_members.items()):
        row = {"date": day.isoformat(), "users": len(members)}
        for offset in (1, 7, 30):
            mature = day + timedelta(days=offset) < now.astimezone(MOSCOW).date()
            row[f"d{offset}"] = rate(sum(day + timedelta(days=offset) in active_days[p.customer_id] for p in members), len(members)) if mature else None
        cohorts.append(row)
    retention = {}
    for offset in (1, 7, 30):
        mature = [p for p in cohort_people if p.first_seen.astimezone(MOSCOW).date() + timedelta(days=offset) < now.astimezone(MOSCOW).date()]
        retention[f"d{offset}"] = rate(sum(p.first_seen.astimezone(MOSCOW).date() + timedelta(days=offset) in active_days[p.customer_id] for p in mature), len(mature))
    eligible = [p for p in cohort_people if p.first_seen + timedelta(days=1) <= now]
    def activated(person, kind):
        at = parse_time(person.firsts.get(kind))
        return bool(at and person.first_seen <= at < person.first_seen + timedelta(days=1))
    activation = [{"key": "new", "users": len(eligible)}] + [
        {"key": kind, "users": sum(activated(p, kind) for p in eligible)} for kind in ("delivery", "trial_exhausted")]
    shoppers = [p for p in people if (at := parse_time(p.firsts.get("shop"))) and start <= at <= now - timedelta(days=7)]
    attempts = [r for r in finance if r.provider != "manual_sbp"]
    by_customer = defaultdict(list)
    for row in attempts:
        by_customer[row.customer_id].append(row)
    def checkout(person, phase):
        began = parse_time(person.firsts["shop"])
        if phase == "method":
            at = parse_time(person.firsts.get("method"))
            return bool(at and began <= at < began + timedelta(days=7))
        return any(r.customer_id == person.customer_id and began <= (r.paid_at if phase == "paid" else r.created_at) < began + timedelta(days=7)
                   for r in by_customer[person.customer_id] if phase != "paid" or payment_status(r) in {"paid", "refunded"} and r.paid_at)
    funnel = [{"key": "shop", "users": len(shoppers)}] + [{"key": phase, "users": sum(checkout(p, phase) for p in shoppers)}
                                                            for phase in ("method", "invoice", "paid")]
    first_paid = {p.customer_id: parse_time(p.firsts["paid"]) for p in people if p.firsts.get("paid")}
    spins = Counter()
    current_active = defaultdict(set)
    for row in current:
        spins[row.customer_id] += row.counts.get("spin", 0)
        if row.counts.get("active"):
            current_active[row.customer_id].add(row.day)
    content_groups = {"clips": defaultdict(Counter), "authors": defaultdict(Counter), "categories": defaultdict(Counter)}
    for row in content:
        for dimension, ident in (("clips", row.clip_id), ("authors", row.author_id), ("categories", row.category)):
            content_groups[dimension][ident].update(row.counts)
    unique_opens = (await session.execute(select(AnalyticsOpenDay.clip_id, AnalyticsOpenDay.author_id, AnalyticsOpenDay.category,
        func.count(distinct(tuple_(AnalyticsOpenDay.customer_id, AnalyticsOpenDay.clip_id)))).where(AnalyticsOpenDay.is_test == is_test,
            AnalyticsOpenDay.day >= start_day, AnalyticsOpenDay.day < end_day)
        .group_by(func.grouping_sets(AnalyticsOpenDay.clip_id, AnalyticsOpenDay.author_id, AnalyticsOpenDay.category)).limit(50_001))).all()
    if len(unique_opens) + budget[0] > 50_000:
        raise ValueError("analytics_report_working_set_limit")
    for clip, author, category, count in unique_opens:
        for dimension, ident in (("clips", clip), ("authors", author), ("categories", category)):
            if ident is not None:
                content_groups[dimension][ident]["open"] = count
    leaderboard = {k: [{"id": ident, **dict(count)} for ident, count in sorted(v.items(), key=lambda x: x[1]["delivery"], reverse=True)[:20]]
                   for k, v in content_groups.items()}
    new_count = len(cohort_people)
    overview = {"new": new_count, "active": len({r.customer_id for r in current if r.counts.get("active")}),
        "payment_dates_complete": not any(payment_status(r) in {"paid", "refunded"} and not r.paid_at for r in finance),
        "first_delivery": sum(start <= parse_time(p.firsts["delivery"]) <= now for p in people if "delivery" in p.firsts),
        "trial_views": totals["trial"], "first_payers": sum(start <= at <= now for at in first_paid.values()),
        "repeat_payers": sum(any(payment_status(r) in {"paid", "refunded"} and r.paid_at and r.paid_at >= start
                                 and r.paid_at > first_paid.get(user, now) for r in by_customer[user]) for user in payers),
        "usd_cents": sum(r.usd_cents for r in net), "rub_cents": sum(r.rub_cents for r in net),
        "stars": sum(r.stars for r in net), "refund_usd_cents": sum(r.usd_cents for r in paid if payment_status(r) == "refunded"),
        "refund_stars": sum(r.stars for r in paid if payment_status(r) == "refunded"), "refund_rub_cents": sum(r.rub_cents for r in paid if payment_status(r) == "refunded"), "manual_grants": len(grants),
        "manual_views": sum(r.units for r in grants), "retention": retention,
        "previous": {"new": sum(bool(p.first_seen and previous <= p.first_seen < start) for p in people),
                     "active": len({r.customer_id for r in activity if r.day < start_day and r.counts.get("active")})},
        "series": [{"date": key, **dict(value)} for key, value in sorted(series.items())]}
    from .circles_payment_analytics import breakdown
    from .circles_trial import rank_key
    ranking = await session.get(ReportSnapshot, rank_key(is_test))
    return {"overview": overview, "activation": {"activation": activation, "checkout": funnel,
        "payment_breakdown": breakdown(finance, start, now),
        "trial_conversion": trial_conversion(cohort_people, finance, now),
        "conversion_v2": conversion_results(cohort_people, finance, now),
        "trial_ranking": {"source_at": ranking.collected_at.isoformat(), "age_seconds": max(0, (now - ranking.collected_at).total_seconds())} if ranking else None,
        "method_shown": {m: totals["method_" + m] for m in ("stars", "crypto", "sbp", "card", "stripe", "cashcrypto")},
        "by_provider": [{"provider": provider, "orders": sum(r.provider == provider for r in paid)} for provider in ("telegram_stars", "crypto_pay", "cispay", "bigpay")],
        "by_product": [{"kind": kind, "orders": sum(r.kind == kind for r in paid)} for kind in ("views", "clip", "author")]},
        "content": {"cohorts": cohorts, "totals": dict(totals), **leaderboard,
                    "active_days_per_user": round(sum(map(len, current_active.values())) / len(current_active), 2) if current_active else None,
                    "deliveries_per_user": round(totals["delivery"] / len(current_active), 2) if current_active else None,
                    "random_users": sum(count > 0 for count in spins.values()),
                    "repeat_random_users": sum(count > 1 for count in spins.values())}}


async def quality_data(client, now):
    queries = {"callback_p50": 'histogram_quantile(0.50,sum by(le)(rate(partners_circles_response_seconds_bucket{kind="callback",status="sent"}[15m])))',
        "callback_p95": 'histogram_quantile(0.95,sum by(le)(rate(partners_circles_response_seconds_bucket{kind="callback",status="sent"}[15m])))',
        "video_p50": 'histogram_quantile(0.50,sum by(le)(rate(partners_circles_response_seconds_bucket{kind="video",status="sent"}[15m])))',
        "video_p95": 'histogram_quantile(0.95,sum by(le)(rate(partners_circles_response_seconds_bucket{kind="video",status="sent"}[15m])))',
        "cold_p95": 'histogram_quantile(0.95,sum by(le)(rate(partners_circles_response_seconds_bucket{kind="video",status="sent",path="cold"}[15m])))',
        "cached_p95": 'histogram_quantile(0.95,sum by(le)(rate(partners_circles_response_seconds_bucket{kind="video",status="sent",path="warm"}[15m])))',
        "responses": 'sum(increase(partners_circles_response_seconds_count{status="sent"}[15m]))',
        "errors": 'sum(increase(partners_circles_response_seconds_count{status!="sent"}[15m]))',
        "cache_hits": 'sum(increase(partners_telegram_media_cache_total{result="hit"}[15m]))',
        "queue_age": 'max(partners_oldest_pending_age_seconds{namespace="gramly-partners"})'}
    for kind, path in (("callback", None), ("video", None), ("cold", "cold"), ("cached", "warm")):
        labels = f'kind="{"callback" if kind == "callback" else "video"}",status="sent"'
        if path:
            labels += f',path="{path}"'
        queries[kind + "_samples"] = 'sum(increase(partners_circles_response_seconds_count{' + labels + '}[15m]))'
    queries = {name: query if "namespace=" in query else query.replace("{", '{namespace="gramly-partners",') for name, query in queries.items()}
    expression = " or ".join(f'label_replace(({query}),"analytics_metric","{name}","","")' for name, query in queries.items())
    response = await client.get(PROM + "/query", params={"query": expression}, timeout=2)
    response.raise_for_status()
    raw = response.json()
    if raw.get("status") != "success":
        raise ValueError("metrics_unavailable")
    import math
    values = {}
    source_timestamps = {}
    for item in raw["data"]["result"]:
        number = float(item["value"][1])
        values[item["metric"]["analytics_metric"]] = number if math.isfinite(number) else None
        source_timestamps[item["metric"]["analytics_metric"]] = item["value"][0]
    return {"values": values, "source_timestamps": source_timestamps, "sample_window_seconds": 900, "source_at": now.isoformat(),
            "sample_sufficient": values.get("responses", 0) >= 20}


async def coverage(session, now, expected_writers=2):
    writers = list(await session.scalars(select(ReportSnapshot).where(ReportSnapshot.key.like("circles:writer:%"))))
    active = [r for r in writers if r.collected_at and r.collected_at > now - timedelta(seconds=30)]
    previous = await session.get(ReportSnapshot, "circles:analytics:coverage")
    prior = previous.payload if previous and previous.payload else {}
    holes = list(prior.get("holes", []))
    boots = sorted(r.key for r in active)
    dropped = sum(r.payload.get("dropped", 0) for r in writers if r.payload)
    # Events arriving after this collection's source clock belong to the next run.
    pending = await session.scalar(select(AnalyticsEvent.at).where(AnalyticsEvent.processed_at.is_(None), AnalyticsEvent.at <= now)
        .order_by(AnalyticsEvent.at, AnalyticsEvent.id).limit(1))
    healthy = expected_writers is not None and len(active) == expected_writers and pending is None
    changed = bool((prior and prior.get("boots") != boots) or dropped > prior.get("dropped", 0))
    began = min((r.payload.get("started_at", now.isoformat()) for r in active), default=now.isoformat())
    if not healthy or changed:
        holes.append({"since": previous.collected_at.isoformat() if previous and previous.collected_at else began,
                      "until": now.isoformat()})
    holes = [h for h in holes if parse_time(h["until"]) > now - timedelta(days=180)]
    old_holes = prior.get("old_holes")
    if len(holes) > 1000:
        condensed = holes[:-1000] + ([old_holes] if old_holes else [])
        old_holes = {"since": min(h["since"] for h in condensed), "until": max(h["until"] for h in condensed)}
    if old_holes and parse_time(old_holes["until"]) <= now - timedelta(days=180):
        old_holes = None
    result = {"tracking_since": prior.get("tracking_since", began), "boots": boots, "dropped": dropped,
              "holes": holes[-1000:], "old_holes": old_holes, "state": "complete" if healthy and not changed else "partial",
              "oldest_pending": pending.isoformat() if pending else None, "writers": len(active), "expected_writers": expected_writers}
    await save(session, "circles:analytics:coverage", result, now)
    return result


def period_coverage(state, now, days):
    end_day = now.astimezone(MOSCOW).date() + timedelta(days=1)
    start = datetime.combine(end_day - timedelta(days=days), time.min, MOSCOW)
    previous = start - timedelta(days=days)
    holes = [*state["holes"], *([state["old_holes"]] if state.get("old_holes") else [])]
    selected = [h for h in holes if parse_time(h["until"]) >= start]
    meta = {k: v for k, v in state.items() if k not in {"boots", "holes", "old_holes"}}
    began = parse_time(state["tracking_since"])
    meta.update(holes=selected, state="partial" if selected else state["state"], period_start_at=start.isoformat(),
        period_complete=state["state"] == "complete" and began <= start and not selected,
        comparison_complete=state["state"] == "complete" and began <= previous and
            not any(parse_time(h["until"]) >= previous for h in holes))
    return meta


async def collect(sessions, client, settings, *, now=None):
    from .worker import hello_busy
    now = now or utcnow()
    if not settings.circles_analytics_enabled or await hello_busy(client, settings.hello_pressure_url):
        return False
    # Existing diagnostics asserts one full healthy minute before setting this gauge to zero.
    response = await client.get(PROM + "/query", params={"query": 'max(partners_hello_paused{namespace="gramly-partners"})'}, timeout=2)
    result = response.json().get("data", {}).get("result", [])
    if response.status_code != 200 or not result or float(result[0]["value"][1]) != 0:
        return False
    response = await client.get(PROM + "/query", params={"query": 'max(kube_deployment_spec_replicas{namespace="gramly-partners",deployment="gramly-partners-worker"})'}, timeout=2)
    expected = response.json().get("data", {}).get("result", [])
    expected_writers = int(float(expected[0]["value"][1])) if response.status_code == 200 and expected else None
    if not expected_writers:
        expected_writers = None
    started = monotonic()
    # Session-scoped lock survives short batch transactions and releases on connection close.
    async with sessions() as lock_session:
        await limits(lock_session)
        locked = await lock_session.scalar(text("SELECT pg_try_advisory_lock(591720261120)"))
        await lock_session.commit()
        if not locked:
            return False
        try:
            # Reuse the same checked-out connection; this collector has exactly one connection.
            for _ in range(20):
                if monotonic() - started >= 12:
                    break
                async with lock_session.begin():
                    await limits(lock_session)
                    count = await roll_events(lock_session, now)
                if count < 500:
                    break
            async with lock_session.begin():
                await limits(lock_session)
                await roll_finance(lock_session, now)
                state = await coverage(lock_session, now, expected_writers=expected_writers)
            # Publish the small current promotion snapshot before draining older campaign changes.
            from .circles_promotions import collect as collect_promotions
            if monotonic() - started < 20:
                async with lock_session.begin():
                    await limits(lock_session)
                    await collect_promotions(lock_session, now)
            for realm in (False, True):
                if realm == (settings.payment_environment == "test") and monotonic() - started < 20:
                    from .circles_workspace import collect_slices
                    async with lock_session.begin():
                        await limits(lock_session)
                        await collect_slices(lock_session, settings, realm, now)
            from .circles_engagement_analytics import collect_pending
            # Advance campaign facts once, then reserve time for every product period.
            async with lock_session.begin():
                await limits(lock_session)
                engagement_count = await collect_pending(lock_session, settings, now, state)
            async with lock_session.begin():
                await limits(lock_session)
                financial = await lock_session.get(ReportSnapshot, "circles:finance:backfill")
                backfill = dict(financial.payload or {})
                waiting = await lock_session.scalar(select(AnalyticsFinanceChange.id).order_by(AnalyticsFinanceChange.id).limit(1))
            financial_state = "complete" if backfill.get("orders_done") and backfill.get("grants_done") and waiting is None else "partial"
            financial_at = utcnow()
            async with lock_session.begin():
                await limits(lock_session)
                await publish_purchase_summary(lock_session, financial_state, financial_at)
            try:
                quality = await quality_data(client, now)
            except (httpx.HTTPError, ValueError, KeyError):
                quality = {"values": {}, "sample_sufficient": False, "state": "unknown"}
            catalogue = reactions = None
            try:
                async with lock_session.begin():
                    await limits(lock_session)
                    catalogue = await catalogue_data(lock_session)
            except DBAPIError:
                logger.warning("circles_analytics_catalogue_unavailable")
            try:
                async with lock_session.begin():
                    await limits(lock_session)
                    reactions = await reaction_data(lock_session, settings.payment_environment == "test", publish_trial=True)
            except (DBAPIError, TimeoutError):
                logger.warning("circles_trial_ranking_deferred")
                return False
            except ValueError:
                logger.warning("circles_analytics_reactions_unavailable")
            for is_test in (False, True):
                if monotonic() - started > 25:
                    break
                from .circles_referral_analytics import period_report
                from .circles_referral_analytics import report as referral_report
                referral = None
                prepared = None
                if is_test == (settings.payment_environment == "test"):
                    # The 7/30/90-day reports share one bounded 90-day working set.
                    async with lock_session.begin():
                        await limits(lock_session)
                        prepared = await product_inputs(lock_session, 90, is_test, now)
                if settings.circles_referrals_started_at and is_test == (settings.payment_environment == "test"):
                    async with lock_session.begin():
                        await limits(lock_session)
                        referral = await referral_report(lock_session, 90, is_test, now)
                for days in (7, 30, 90):
                    if monotonic() - started > 27:
                        break
                    active_realm = is_test == (settings.payment_environment == "test")
                    data = dict.fromkeys(("overview", "activation", "content", "referrals"))
                    if active_realm:
                        async with lock_session.begin():
                            await limits(lock_session)
                            data = await product_data(lock_session, days, is_test, now, prepared)
                        for section in ("overview", "content"):
                            data[section].update(catalogue=catalogue, reactions=reactions)
                        data["referrals"] = period_report(referral, days, now) if referral else None
                    meta = {**period_coverage(state, now, days), "financial_state": financial_state}
                    if active_realm and not data["overview"]["payment_dates_complete"]:
                        meta.update(financial_state="partial", financial_reason="payment_timestamp_missing")
                    if not active_realm:
                        meta.update(state="unknown", period_complete=False, comparison_complete=False,
                                    tracking_since=None, reason="inactive_realm", writers=0, expected_writers=None)
                    referral_meta = dict(meta)
                    epoch = settings.circles_referrals_started_at
                    if active_realm and epoch:
                        beginning = (now.astimezone(MOSCOW) - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
                        referral_meta.update(tracking_since=epoch.isoformat(), comparison_complete=False,
                            period_complete=epoch <= beginning, state="complete" if epoch <= beginning and financial_state == "complete" else "partial")
                    collected_at = utcnow()
                    reports = [{"key": f"circles:analytics:{int(is_test)}:{days}:{section}", "parameters": {},
                        "payload": {"data": values, "coverage": referral_meta if section == "referrals" else meta, "period_days": days, "source_at": now.isoformat(),
                            "financial_source_at": financial_at.isoformat(), "status": "ready" if active_realm else "unknown", "is_test": is_test},
                        "collected_at": collected_at, "retry_after": collected_at}
                        for section, values in {**data, "quality": quality if active_realm else None}.items()]
                    async with lock_session.begin():
                        await limits(lock_session)
                        statement = insert(ReportSnapshot).values(reports)
                        await lock_session.execute(statement.on_conflict_do_update(index_elements=[ReportSnapshot.key],
                            set_={"payload": statement.excluded.payload, "collected_at": statement.excluded.collected_at}))
            # Drain remaining campaign changes without starving7/30/90-day snapshots.
            for _ in range(19):
                if engagement_count is None or engagement_count < 500 or monotonic() - started >= 27:
                    break
                async with lock_session.begin():
                    await limits(lock_session)
                    engagement_count = await collect_pending(lock_session, settings, now, state)
            async with lock_session.begin():
                await limits(lock_session)
                for model, field, cutoff in ((AnalyticsEvent, AnalyticsEvent.at, now - timedelta(days=30)),
                    (AnalyticsDay, AnalyticsDay.day, (now - timedelta(days=180)).date()),
                    (AnalyticsSlice, AnalyticsSlice.day, (now - timedelta(days=180)).date()),
                    (AnalyticsDirty, AnalyticsDirty.day, (now - timedelta(days=180)).date()),
                    (AnalyticsOpenDay, AnalyticsOpenDay.day, (now - timedelta(days=180)).date()),
                    (AnalyticsContentDay, AnalyticsContentDay.day, (now - timedelta(days=180)).date())):
                    columns = list(model.__table__.primary_key.columns)
                    query = select(*columns).where(field < cutoff)
                    if model is AnalyticsEvent:
                        query = query.where(AnalyticsEvent.processed_at.is_not(None))
                    keys = query.order_by(*columns).limit(500)
                    await lock_session.execute(delete(model).where(tuple_(*columns).in_(keys)))
            return True
        finally:
            await lock_session.rollback()
            await limits(lock_session)
            await lock_session.execute(text("SELECT pg_advisory_unlock(591720261120)"))
            await lock_session.commit()


async def main():
    settings = get_settings()
    sessions = build_session_factory(settings.model_copy(update={"database_pool_size": 1}))
    try:
        async with httpx.AsyncClient() as client, asyncio.timeout(30):
            await collect(sessions, client, settings)
    except Exception as error:
        cause = error.__cause__ or error
        locations = [f"{frame.name}:{frame.lineno}" for frame in traceback.extract_tb(error.__traceback__)
                     if "/gramly_partners/" in frame.filename]
        logger.warning("circles_analytics_collection_deferred error_class=%s cause_class=%s location=%s",
                       type(error).__name__, type(cause).__name__, locations[-1] if locations else "unknown")
    finally:
        await sessions.kw["bind"].dispose()


if __name__ == "__main__":
    asyncio.run(main())
