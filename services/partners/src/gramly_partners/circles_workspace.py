"""Prepared daily membership/financial aggregates. HTTP reads never run collection."""
from collections import Counter, defaultdict
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from json import dumps
from time import monotonic
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert

from .circles_analytics import parse_time
from .circles_analytics_models import (
    AnalyticsDay,
    AnalyticsDirty,
    AnalyticsFinance,
    AnalyticsFinanceChange,
    AnalyticsOpenDay,
    AnalyticsPerson,
    AnalyticsSlice,
)
from .circles_models import Author, Clip, Customer, CustomerBotState, Order
from .circles_payment_analytics import payment_status
from .circles_referral_models import ReferralEntry, ReferralParticipant, ReferralSale
from .maintenance import ReportSnapshot
from .models import utcnow

MOSCOW = ZoneInfo("Europe/Moscow")
# Verified migration release proof; never substitute the date of a later deployment.
CUTOVER = datetime(2026, 11, 25, 15, 35, 9, 677268, tzinfo=UTC)
MAX_ROWS = 50_000
# shortcut: bound prepared-period memory to 16MiB; add period rollups before this ceiling is reached.
MAX_REPORT_BYTES = 16 * 1024 * 1024
FIELDS = ("rub_cents", "usd_cents", "stars")


def midnight(day):
    return datetime.combine(day, time.min, MOSCOW)


def ratio(a, b):
    return {"numerator": a, "denominator": b, "percent": round(100 * a / b, 1) if b else None}


def bounds(period="since", since=None, until=None, now=None, *, after_cutover=True):
    now = now or utcnow()
    today = now.astimezone(MOSCOW).date()
    end = until or today
    if period == "custom":
        if since is None or until is None:
            raise HTTPException(422, "Укажите обе даты")
        start = since
    elif period == "yesterday":
        start = end = today - timedelta(days=1)
    elif period == "today":
        start = end = today
    elif period in {"7", "30", "90"}:
        start = end - timedelta(days=int(period) - 1)
    elif period == "since":
        start = CUTOVER.astimezone(MOSCOW).date()
    else:
        raise HTTPException(422, "Неизвестный период")
    if end > today or end < start or (period == "custom" and (end-start).days >= 90):
        raise HTTPException(422, "Выберите период до 90 дней, не позднее сегодняшнего дня")
    start = max(start, CUTOVER.astimezone(MOSCOW).date()) if after_cutover else start
    if start > end:
        raise HTTPException(422, "Период предшествует переезду; старые платежи доступны в архиве")
    return start, end


async def dirty(session, customers, dates=(), *, activity_days=None, firsts_changed=()):
    """One bounded batch after source changes; no SQL in user-facing analytics staging."""
    ids = list(customers)
    pairs = set(dates)
    if ids:
        rows = (await session.execute(select(Customer.id, Customer.is_test, CustomerBotState.started_at, ReferralParticipant.joined_at)
            .join(CustomerBotState, CustomerBotState.customer_id == Customer.id)
            .outerjoin(ReferralParticipant, ReferralParticipant.customer_id == Customer.id)
            .where(Customer.id.in_(ids), CustomerBotState.started_at >= CUTOVER).limit(1001))).all()
        if len(rows) > 1000:
            raise ValueError("workspace_dirty_batch_limit")
        for ident, realm, started, joined in rows:
            day = started.astimezone(MOSCOW).date()
            if activity_days is None or ident in firsts_changed or any(
                    (at-day).days in (1, 7, 30) for at in activity_days.get(ident, ())):
                pairs.add((realm, day))
            if joined and (activity_days is None or ident in firsts_changed):
                pairs.add((realm, joined.astimezone(MOSCOW).date()))
    values = [{"is_test": realm, "day": day} for realm, day in pairs
              if day >= CUTOVER.astimezone(MOSCOW).date()]
    if values:
        await session.execute(insert(AnalyticsDirty).values(values).on_conflict_do_nothing())


async def rows(session, query, budget):
    result = list(await session.execute(query.limit(max(0, MAX_ROWS - budget[0]) + 1)))
    budget[0] += len(result)
    if budget[0] > MAX_ROWS:
        raise ValueError("workspace_working_set_limit")
    return result


def amounts(orders, refunds=None):
    refunds = refunds or {}
    result = dict.fromkeys(FIELDS, 0)
    for row in orders:
        if payment_status(row) not in {"paid", "refunded"}:
            continue
        key = {"RUB": "rub_cents", "USD": "usd_cents", "XTR": "stars"}.get(row.currency)
        if key is None:
            continue
        value = getattr(row, key)
        refund = refunds.get(row.id, value if payment_status(row) == "refunded" else 0)
        result[key] += max(0, value - refund)
    return result


def cohort(started, firsts, orders, days, now, refunds=None):
    result = {"id": started.customer_id, "at": started.started_at.isoformat()}
    start = started.started_at
    for hours in (24, 168):
        mature = start + timedelta(hours=hours) <= now
        if not mature:
            result[str(hours)] = {"mature": False}
            continue
        paid = [r for r in orders if r.paid_at and start <= r.paid_at < start + timedelta(hours=hours)
                and payment_status(r) in {"paid", "refunded"}]
        # Each stage is ordered, unlike the old collection of unrelated event counts.
        cursor = start
        stages = [True]
        for kind in ("trial_delivery", "shop"):
            at = parse_time(firsts.get("workspace_" + kind) or firsts.get(kind))
            passed = bool(stages[-1] and at and cursor <= at < start + timedelta(hours=hours))
            stages.append(passed)
            if passed:
                cursor = at
        invoices = [r for r in orders if r.invoice_created and cursor <= r.created_at < start + timedelta(hours=hours)] if stages[-1] else []
        stages.append(bool(invoices))
        invoice_ids = {r.id for r in invoices}
        stages.append(any(r.id in invoice_ids for r in paid))
        result[str(hours)] = {"mature": mature, "paid": bool(paid), "repeat": len(paid) >= 2,
                              "stages": stages, "amounts": amounts(paid, refunds)}
    for offset in (1, 7, 30):
        target = start.astimezone(MOSCOW).date() + timedelta(days=offset)
        result["d" + str(offset)] = target in days if target < now.astimezone(MOSCOW).date() else None
    return result


async def prepare_day(session, settings, realm, day, now):
    budget = [0]
    lower, upper = max(midnight(day), CUTOVER), min(midnight(day + timedelta(days=1)), now)
    bot = settings.interface_bot_id
    activity = await rows(session, select(AnalyticsDay).join(CustomerBotState,
        CustomerBotState.customer_id == AnalyticsDay.customer_id).where(AnalyticsDay.is_test == realm,
        AnalyticsDay.day == day, CustomerBotState.interface_bot_id == bot), budget)
    starters = await rows(session, select(CustomerBotState, Customer.inviter_id, AnalyticsPerson.firsts)
        .join(Customer, Customer.id == CustomerBotState.customer_id)
        .outerjoin(AnalyticsPerson, AnalyticsPerson.customer_id == Customer.id)
        .where(Customer.is_test == realm, CustomerBotState.interface_bot_id == bot,
               CustomerBotState.started_at >= lower, CustomerBotState.started_at < upper), budget)
    referred = await rows(session, select(ReferralParticipant).where(ReferralParticipant.is_test == realm,
        ReferralParticipant.joined_at >= lower, ReferralParticipant.joined_at < upper), budget)
    customer_ids = {s.customer_id for s, _, _ in starters} | {r.customer_id for r, in referred}
    financial = await rows(session, select(AnalyticsFinance).join(Order, AnalyticsFinance.id == "order:" + Order.id)
        .where(AnalyticsFinance.is_test == realm, Order.interface_bot_id == bot,
            or_((AnalyticsFinance.created_at >= lower) & (AnalyticsFinance.created_at < upper),
                (AnalyticsFinance.paid_at >= lower) & (AnalyticsFinance.paid_at < upper),
                AnalyticsFinance.customer_id.in_(customer_ids))), budget)
    orders = [r for r, in financial]
    refunds = {"order:" + ident: amount for ident, amount in (await session.execute(
        select(ReferralSale.order_id, ReferralSale.refunded_amount).where(ReferralSale.order_id.in_(
            [r.id.removeprefix("order:") for r in orders]), ReferralSale.refunded_amount > 0))).all()} if orders else {}
    by_customer = defaultdict(list)
    for order in orders:
        by_customer[order.customer_id].append(order)
    future = await rows(session, select(AnalyticsDay).where(AnalyticsDay.is_test == realm,
        AnalyticsDay.customer_id.in_(customer_ids), AnalyticsDay.day >= day,
        AnalyticsDay.day <= min(day + timedelta(days=30), now.astimezone(MOSCOW).date())), budget) if customer_ids else []
    active_days = defaultdict(set)
    for r, in future:
        if r.counts.get("active"):
            active_days[r.customer_id].add(r.day)
    people = [cohort(s, firsts or {}, by_customer[s.customer_id], active_days[s.customer_id], now, refunds) for s, _, firsts in starters]
    invited = []
    for participant, in referred:
        paid = [r for r in by_customer[participant.customer_id] if r.paid_at and r.paid_at >= participant.joined_at
                and payment_status(r) in {"paid", "refunded"}]
        mature = participant.joined_at + timedelta(days=7) <= now
        invited.append({"id": participant.customer_id, "inviter": participant.inviter_id,
            "at": participant.joined_at.isoformat(), "payer": bool(paid), "orders": len(paid),
            "mature": mature, "paid7": any(r.paid_at < participant.joined_at + timedelta(days=7) for r in paid), **amounts(paid, refunds)})
    groups = defaultdict(Counter)
    inviters = dict((await session.execute(select(Customer.id, Customer.inviter_id)
        .where(Customer.id.in_({r.customer_id for r in orders})))).all()) if orders else {}
    first_paid = dict((await session.execute(select(AnalyticsFinance.customer_id, AnalyticsFinance.id)
        .join(Order, AnalyticsFinance.id == "order:" + Order.id).where(AnalyticsFinance.customer_id.in_(inviters),
        AnalyticsFinance.is_test == realm, Order.interface_bot_id == bot, AnalyticsFinance.paid_at.is_not(None),
        AnalyticsFinance.payment_status.in_(("paid", "refunded"))).distinct(AnalyticsFinance.customer_id)
        .order_by(AnalyticsFinance.customer_id, AnalyticsFinance.paid_at, AnalyticsFinance.id))).all()) if orders else {}
    for order in orders:
        state = payment_status(order)
        for basis, stamp in (("created", order.created_at), ("paid", order.paid_at)):
            if stamp is None or not lower <= stamp < upper:
                continue
            key = (basis, order.customer_id, inviters.get(order.customer_id), order.provider,
                   order.method or "unknown", order.kind, state, order.currency or "unknown")
            value = groups[key]
            value.update(first=int(state in {"paid", "refunded"} and order.id == first_paid.get(order.customer_id)),
                repeat=int(state in {"paid", "refunded"} and order.id != first_paid.get(order.customer_id)), attempts=1, invoices=int(order.invoice_created), paid=int(state in {"paid", "refunded"}),
                refunded=int(state == "refunded" or refunds.get(order.id, 0) > 0), review=int(order.status in {"review", "invoice_unknown"}),
                pending=int(state in {"queued", "creating", "pending", "checkout"}),
                failed=int(state in {"failed", "expired", "dead"}), **amounts([order], refunds))
            if state == "refunded" or refunds.get(order.id):
                value.update(charged_amount_unknown=1, merchant_amount_unknown=1, buyer_fee_unknown=1)
            if state == "paid" and not refunds.get(order.id):
                unit = {"RUB": "rub_cents", "USD": "usd_cents", "XTR": "stars"}.get(order.currency)
                nominal = getattr(order, unit) if unit else None
                if order.charged_amount is not None and nominal is not None and order.charged_amount >= nominal:
                    value["buyer_fee_" + unit] += order.charged_amount - nominal
                else:
                    value["buyer_fee_unknown"] += 1
                for field in ("charged_amount", "merchant_amount"):
                    if getattr(order, field) is None:
                        value[field + "_unknown"] += 1
                    elif field != "merchant_amount" or order.merchant_currency == order.currency:
                        value[field] += getattr(order, field)
                        unit = {"RUB": "rub_cents", "USD": "usd_cents", "XTR": "stars"}.get(order.currency)
                        if unit:
                            value[field + "_" + unit] += getattr(order, field)
                    else:
                        value[field + "_unknown"] += 1
    earnings = await rows(session, select(ReferralEntry).where(ReferralEntry.is_test == realm,
        ReferralEntry.at >= lower, ReferralEntry.at < upper), budget)
    earned = Counter()
    referral_finance = Counter()
    for entry, in earnings:
        referral_finance.update(entry.metrics)
        if entry.customer_id is not None:
            earned[entry.customer_id] += entry.metrics.get("commission_micro", 0)
    from .circles_analytics_models import AnalyticsContentDay
    contents = await rows(session, select(AnalyticsContentDay, Clip.title, Author.name)
        .join(Clip, Clip.id == AnalyticsContentDay.clip_id).join(Author, Author.id == AnalyticsContentDay.author_id)
        .where(AnalyticsContentDay.is_test == realm, AnalyticsContentDay.day == day), budget)
    openings = await rows(session, select(AnalyticsOpenDay.customer_id, AnalyticsOpenDay.clip_id).where(
        AnalyticsOpenDay.is_test == realm, AnalyticsOpenDay.day == day), budget)
    payload = {"openings": [[customer, clip] for customer, clip in openings] if midnight(day) >= CUTOVER else [], "people": people, "invited": invited, "earnings": dict(earned), "referral_finance": dict(referral_finance),
        "activity": [{"id": r.customer_id, **r.counts} for r, in activity] if midnight(day) >= CUTOVER else [],
        "content": [{"id": r.clip_id, "title": title, "author_id": r.author_id, "author": author,
                     "category": r.category, **r.counts} for r, title, author in contents] if midnight(day) >= CUTOVER else [],
        "payments": [{"basis": k[0], "customer": k[1], "inviter": k[2], "provider": k[3], "method": k[4],
            "kind": k[5], "status": k[6], "currency": k[7], **dict(v)} for k, v in groups.items()]}
    size = len(dumps(payload).encode())
    if size > 2 * 1024 * 1024:
        raise ValueError("workspace_slice_size_limit")
    await session.execute(insert(AnalyticsSlice).values(interface_bot_id=bot, is_test=realm, day=day,
        payload=payload, size_bytes=size, source_at=now).on_conflict_do_update(
            index_elements=[AnalyticsSlice.interface_bot_id, AnalyticsSlice.is_test, AnalyticsSlice.day],
            set_={"payload": payload, "size_bytes": size, "source_at": now}))


async def collect_slices(session, settings, realm, now):
    from .circles_analytics_collect import save
    key = f"circles:workspace:{settings.interface_bot_id}:{int(realm)}"
    saved = await session.get(ReportSnapshot, key)
    today = now.astimezone(MOSCOW).date()
    initial = saved is None
    if initial:
        began = max(CUTOVER.astimezone(MOSCOW).date(), today - timedelta(days=179))
        await dirty(session, (), [(realm, began + timedelta(days=d)) for d in range((today-began).days+1)])
    # Rolling24h/7d cohorts mature during the day; calendar retention changes once per day.
    await dirty(session, (), [(realm, today - timedelta(days=d)) for d in (0, 1, 7)])
    if not saved or (saved.payload or {}).get("calendar_refresh_day") != today.isoformat():
        await dirty(session, (), [(realm, today - timedelta(days=d)) for d in (2, 8, 31)])
    # Publish today first, then the least recently prepared work so old days cannot starve new data.
    pending = list(await session.scalars(select(AnalyticsDirty).where(AnalyticsDirty.is_test == realm)
        .outerjoin(AnalyticsSlice, and_(AnalyticsSlice.interface_bot_id == settings.interface_bot_id,
            AnalyticsSlice.is_test == AnalyticsDirty.is_test, AnalyticsSlice.day == AnalyticsDirty.day))
        .order_by(AnalyticsDirty.day != today, AnalyticsSlice.source_at.asc().nulls_first(), AnalyticsDirty.day)
        .limit(3 if initial else 8)))
    started = monotonic()
    for item in pending:
        if monotonic() - started > 8:
            break
        await prepare_day(session, settings, realm, item.day, now)
        await session.delete(item)
    await session.flush()
    remaining = await session.scalar(select(AnalyticsDirty.day).where(AnalyticsDirty.is_test == realm).limit(1))
    finance = await session.get(ReportSnapshot, "circles:finance:backfill")
    waiting = await session.scalar(select(AnalyticsFinanceChange.id).where(AnalyticsFinanceChange.at <= now).limit(1))
    missing_date = await session.scalar(select(AnalyticsFinance.id).join(Order, AnalyticsFinance.id == "order:" + Order.id)
        .where(AnalyticsFinance.is_test == realm, Order.interface_bot_id == settings.interface_bot_id,
               AnalyticsFinance.payment_status.in_(("paid", "refunded")), AnalyticsFinance.paid_at.is_(None)).limit(1))
    financial_complete = bool(missing_date is None and finance and finance.payload.get("orders_done") and finance.payload.get("grants_done") and waiting is None)
    valuation = await session.scalar(select(ReferralSale.order_id).where(ReferralSale.is_test == realm, ReferralSale.stage == "valuation").limit(1))
    await save(session, key, {"backfill_complete": remaining is None, "financial_complete": financial_complete,
        "referrals_complete": bool(settings.circles_referrals_started_at and valuation is None),
        "calendar_refresh_day": today.isoformat(),
        "cutover_at": CUTOVER.isoformat(), "source_at": now.isoformat()}, now)


def payment_matches(row, filters):
    return all(not value or value == "all" or str(row.get(key)) == str(value) for key, value in filters.items())


def combine(slices, lower, upper, now, filters=None, basis="created", group="day"):
    filters = filters or {}
    people, invited, activity, contents, payments = [], [], [], [], []
    earnings = Counter()
    referral_finance = Counter()
    openings = set()
    for day, payload in slices:
        if lower <= day <= upper:
            referral_finance.update(payload.get("referral_finance", {}))
            people.extend(payload.get("people", []))
            invited.extend(payload.get("invited", []))
            activity.extend({**r, "day": day.isoformat()} for r in payload.get("activity", []))
            contents.extend(payload.get("content", []))
            openings.update(tuple(r) for r in payload.get("openings", []))
            payments.extend({**r, "day": day.isoformat()} for r in payload.get("payments", [])
                            if r["basis"] == basis and payment_matches(r, filters))
            earnings.update({int(k): v for k, v in payload.get("earnings", {}).items() if k != "null"})
    active = {r["id"] for r in activity if r.get("active")}
    totals = Counter()
    daily = defaultdict(Counter)
    for r in activity:
        values = {k: v for k, v in r.items() if k not in {"id", "day"}}
        totals.update(values)
        daily[r["day"]].update(values)
    cohorts = {}
    for hours in (24, 168):
        mature = [p[str(hours)] for p in people if p[str(hours)]["mature"]]
        money = Counter()
        for p in mature:
            money.update(p["amounts"])
        cohorts[str(hours)] = {"conversion": ratio(sum(p["paid"] for p in mature), len(mature)),
            "repeat": ratio(sum(p["repeat"] for p in mature), len(mature)), "immature": len(people)-len(mature),
            "per_user": {key: str(Decimal(money[key]) / len(mature)) if mature else None for key in FIELDS},
            "funnel": [sum(p["stages"][i] for p in mature) for i in range(5)]}
    retention = {key: ratio(sum(p[key] is True for p in people), sum(p[key] is not None for p in people)) for key in ("d1", "d7", "d30")}
    referrers = defaultdict(lambda: {"starts": 0, "payers": 0, "orders": 0, "mature": 0, "paid7": 0,
                                    "rub_cents": 0, "usd_cents": 0, "stars": 0})
    for r in invited:
        target = referrers[r["inviter"]]
        for key, value in {"starts": 1, "payers": int(r["payer"]), "orders": r["orders"],
            "mature": int(r["mature"]), "paid7": int(r["mature"] and r["paid7"]), **{k: r[k] for k in FIELDS}}.items():
            target[key] += value
    refs = [{"id": ident, **value, "conversion": ratio(value["paid7"], value["mature"]),
             "immature": value["starts"]-value["mature"], "earned_micro": earnings[ident]} for ident, value in referrers.items()]
    groups = defaultdict(Counter)
    summary = Counter()
    for row in payments:
        values = {k: v for k, v in row.items() if isinstance(v, int) and k not in {"customer", "inviter"}}
        summary.update(values)
        groups[str(row.get(group, "unknown"))].update(values)
    content = {}
    spins = Counter()
    for row in activity:
        spins[row["id"]] += row.get("spin", 0)
    for row in contents:
        ident = row["id"]
        target = content.setdefault(ident, {k: row[k] for k in ("id", "title", "author", "author_id", "category")})
        for key in ("delivery", "view", "like", "dislike"):
            target[key] = target.get(key, 0) + row.get(key, 0)
    opening_counts = Counter(clip for _, clip in openings)
    for item in content.values():
        item["open"] = opening_counts[item["id"]]
    return {"overview": {"unique_opens": len(openings), "random_users": sum(v > 0 for v in spins.values()),
            "repeat_random_users": sum(v > 1 for v in spins.values()), "started": len(people), "active": len(active), "cohorts": cohorts, "retention": retention,
            "totals": dict(totals), "series": [{"date": k, **dict(v)} for k, v in sorted(daily.items())]},
        "referral_finance": dict(referral_finance), "referrers": refs, "invited": invited, "content": sorted(content.values(), key=lambda r: (-r.get("delivery", 0), r["id"]))[:30],
        "payments": {"summary": {**dict.fromkeys(FIELDS, 0), **dict(summary)}, "groups": [{"key": k, **dict(v)} for k, v in sorted(groups.items())],
                     "payers": len({r["customer"] for r in payments if r.get("paid")}),
                     "first_payers": len({r["customer"] for r in payments if r.get("first")}),
                     "repeat_payers": len({r["customer"] for r in payments if r.get("repeat")}), "basis": basis}}


async def read(session, settings, realm, period="since", since=None, until=None, *, filters=None, basis="created", group="day"):
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    await session.execute(text("SET LOCAL lock_timeout='50ms'"))
    now = utcnow()
    lower, upper = bounds(period, since, until, now)
    if (upper-lower).days >= 180:
        raise HTTPException(422, "Доступны последние 180 дней; уточните период")
    saved = await session.get(ReportSnapshot, f"circles:workspace:{settings.interface_bot_id}:{int(realm)}")
    size = await session.scalar(select(func.sum(AnalyticsSlice.size_bytes)).where(
        AnalyticsSlice.interface_bot_id == settings.interface_bot_id, AnalyticsSlice.is_test == realm,
        AnalyticsSlice.day >= lower, AnalyticsSlice.day <= upper))
    if size and size > MAX_REPORT_BYTES:
        raise HTTPException(422, "Уменьшите период: превышен размер готового отчёта")
    result = await session.stream_scalars(select(AnalyticsSlice).where(AnalyticsSlice.interface_bot_id == settings.interface_bot_id,
        AnalyticsSlice.is_test == realm, AnalyticsSlice.day >= lower, AnalyticsSlice.day <= upper)
        .order_by(AnalyticsSlice.day).limit(180).execution_options(yield_per=1))
    prepared, actual_size = [], 0
    try:
        async for row in result:
            actual_size += len(dumps(row.payload))
            if actual_size > MAX_REPORT_BYTES:
                raise HTTPException(422, "Уменьшите период: превышен размер готового отчёта")
            prepared.append(row)
    finally:
        await result.close()
    data = combine([(r.day, r.payload) for r in prepared], lower, upper, now, filters, basis, group)
    financial_ready = bool(saved and saved.payload.get("financial_complete"))
    collected = saved.collected_at if saved else None
    source = min((r.source_at for r in prepared), default=None)
    latest = max((r.source_at for r in prepared), default=None)
    stale = not collected or (now-collected).total_seconds() > 1200
    expected_days = (upper-lower).days+1
    # Unrelated historical rebuilds must not hide an already prepared period.
    complete = bool(saved and len(prepared) == expected_days)
    pending_days = list(await session.scalars(select(AnalyticsDirty.day).where(
        AnalyticsDirty.is_test == realm, AnalyticsDirty.day >= lower, AnalyticsDirty.day <= upper)
        .order_by(AnalyticsDirty.day).limit(180)))
    source_by_day = {r.day: r.source_at for r in prepared}
    pending_old = any(day not in source_by_day or (now-source_by_day[day]).total_seconds() > 1200 for day in pending_days)
    coverage = await session.get(ReportSnapshot, "circles:analytics:coverage")
    observed = coverage.payload if coverage else {}
    holes = [h for h in [*observed.get("holes", []), *([observed["old_holes"]] if observed.get("old_holes") else [])] if parse_time(h["until"]) >= midnight(lower) and parse_time(h["since"]) <= min(now, midnight(upper+timedelta(days=31)))]
    began = parse_time(observed.get("tracking_since"))
    behavioral = complete and not pending_days and not stale and observed.get("state") == "complete" and not holes and began and began <= max(midnight(lower), CUTOVER)
    catalogue = await session.get(ReportSnapshot, f"circles:analytics:{int(realm)}:7:content")
    data["catalogue"] = (catalogue.payload.get("data") or {}).get("catalogue") if catalogue else None
    data["reactions"] = (catalogue.payload.get("data") or {}).get("reactions") if catalogue else None
    data.update(source_at=source.isoformat() if source else None, collected_at=collected.isoformat() if collected else None,
        latest_slice_at=latest.isoformat() if latest else None, stale=stale, since=lower.isoformat(), until=upper.isoformat(),
        coverage={"financial": complete and not pending_days and financial_ready and not stale,
                  "referrals": complete and not pending_days and financial_ready and not stale and bool(saved and saved.payload.get("referrals_complete")), "behavior": bool(behavioral), "prepared": complete,
                  "available_days": len(prepared), "expected_days": expected_days,
                  "pending_days": [day.isoformat() for day in pending_days], "pending_old": pending_old,
                  "backfill_complete": bool(saved and saved.payload.get("backfill_complete")),
                  "holes": len(holes), "tracking_since": observed.get("tracking_since"), "partial_cutover_day": midnight(lower)<CUTOVER})
    return data
