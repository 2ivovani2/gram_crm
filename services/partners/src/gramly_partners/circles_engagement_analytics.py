"""Incremental task/campaign facts; HTTP reads only bounded prepared daily snapshots."""
import copy
import json
from collections import defaultdict
from datetime import date, datetime, timedelta
from zlib import crc32

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import Text, delete, func, select

from .auth import AdminDep, SessionDep, SettingsDep
from .circles_analytics_models import AnalyticsFinanceChange
from .circles_campaign_models import Campaign, CampaignAttribution, CampaignChange, CampaignRecipient
from .circles_models import Customer, Task, TaskChannelClaim
from .circles_referral_models import ReferralSale
from .circles_workspace import MOSCOW, bounds, ratio
from .maintenance import ReportSnapshot
from .models import utcnow

router = APIRouter()
MAX_BYTES = 4 * 1024 * 1024
MAX_ENTRIES = 50_000
SHARDS = 32
SECTIONS = ("tasks", "recipients", "orders", "actions")
TASK_FIELDS = ("opens", "checks", "errors", "rewarded", "issued_views")
NOTICE_FIELDS = ("eligible", "queued", "sending", "sent", "error", "cancelled", "unknown", "clicked",
                 "task_completions", "video_deliveries", "orders_created", "orders_paid", "refunds",
                 "rub_cents", "usd_cents", "stars", "immature", "opted_out", "delivery_unavailable", "unknown_clicks")


def enabled(settings):
    return bool(settings and (settings.circles_tasks_enabled or settings.circles_campaigns_enabled))


def prefix(settings, realm):
    return f"circles:engagement:{settings.interface_bot_id}:{int(realm)}:"


def status_key(settings, realm):
    return prefix(settings, realm) + "status"


def aggregate_prefix(settings, realm):
    return f"circles:campaign-summary:{settings.interface_bot_id}:{int(realm)}:"


def stamp(value):
    return value.isoformat() if value is not None else None


async def click_candidates(session, settings, customers, first, last, realm=None):
    """Keep the last click at event time, even when newer clicks already arrived."""
    click_at = func.coalesce(CampaignRecipient.last_clicked_at, CampaignRecipient.clicked_at)
    query = select(CampaignRecipient).where(
        CampaignRecipient.customer_id.in_(customers), CampaignRecipient.interface_bot_id == settings.interface_bot_id,
        click_at >= first - timedelta(hours=24))
    if realm is not None:
        query = query.where(CampaignRecipient.is_test == realm)
    recipients = list(await session.scalars(query.order_by(click_at.desc(), CampaignRecipient.id.desc()).limit(5001)))
    if len(recipients) > 5000:
        raise ValueError("engagement_click_working_set_limit")
    by_id = {r.id: r for r in recipients}
    changes = list(await session.scalars(select(CampaignChange).where(
        CampaignChange.recipient_id.in_(by_id), CampaignChange.event.in_(("click", "click_repeat", "click_after_unknown")),
        CampaignChange.at >= first - timedelta(hours=24), CampaignChange.at <= last)
        .order_by(CampaignChange.at.desc(), CampaignChange.id.desc()).limit(5001))) if by_id else []
    if len(changes) > 5000:
        raise ValueError("engagement_click_working_set_limit")
    candidates = [(by_id[c.recipient_id], datetime.fromisoformat(c.data.get("last_clicked_at") or c.data["clicked_at"]))
                  for c in changes if c.data.get("last_clicked_at") or c.data.get("clicked_at")]
    # First/last snapshots also cover a click whose journal committed after this read.
    candidates.extend((r, at) for r in recipients for at in (r.clicked_at, r.last_clicked_at)
                      if at and first - timedelta(hours=24) <= at <= last)
    return sorted(candidates, key=lambda pair: (pair[1], pair[0].id), reverse=True)


def order_counts(order):
    result = dict.fromkeys(NOTICE_FIELDS, 0)
    clicked, created, paid = (parse(order.get(k)) for k in ("clicked_at", "created_at", "paid_at"))
    if not clicked or not created or not clicked <= created <= clicked + timedelta(hours=24):
        return result
    result["orders_created"] = 1
    if paid and clicked <= paid <= clicked + timedelta(hours=24) and order["payment_status"] in {"paid", "refunded"}:
        result["orders_paid"] = 1
        result["refunds"] = int(order["payment_status"] == "refunded" or order.get("refund", 0) > 0)
        for field in ("rub_cents", "usd_cents", "stars"):
            amount = order.get(field) or 0
            refunded = amount if order["payment_status"] == "refunded" else order.get("refund", 0)
            result[field] = max(0, amount - refunded) if amount else 0
    return result


def recipient_counts(value):
    counts = dict.fromkeys(NOTICE_FIELDS, 0)
    if not value:
        return counts, None
    confirmed = bool(value["status"] == "sent" and value.get("sent_at") and value.get("message_id"))
    counts["eligible"] = 1
    state = "queued" if value["status"] == "scheduled" else value["status"]
    counts["unknown" if state == "sent" and not confirmed else state] = 1
    counts["clicked"] = int(bool(confirmed and value.get("clicked_at")))
    counts["unknown_clicks"] = int(bool(not confirmed and value.get("clicked_at")))
    counts["opted_out"] = int(bool(value.get("opted_out")))
    counts["delivery_unavailable"] = int(bool(value.get("blocked")))
    clicked = parse(value.get("clicked_at"))
    # Hourly cohorts remain immature until the entire hour has a full 24h window.
    cohort = (clicked.replace(minute=0, second=0, microsecond=0).isoformat(),
              [1, int(confirmed), int(confirmed and value.get("paid_orders", 0) > 0)]) if clicked else None
    return counts, cohort


async def apply(session, settings, realm, entries, now):
    """Overwrite bounded facts and apply summary deltas with the same source commit."""
    entries = [e for e in entries if e[0] >= now - timedelta(days=180)]
    def fact_key(at, section, ident, value=None):
        shard_key = str(value[1]) if section == "tasks" else str(ident)
        return prefix(settings, realm) + at.astimezone(MOSCOW).date().isoformat() + f"~{crc32(shard_key.encode()) % SHARDS:02}"
    selected = {fact_key(at, section, ident, value) for at, section, ident, value in entries}
    selected.update(fact_key(at, "recipients", value["recipient_id"]) for at, section, _, value in entries if section == "orders")
    aggregate_keys = {aggregate_prefix(settings, realm) + at.astimezone(MOSCOW).date().isoformat() for at, *_ in entries}
    snapshots = {r.key: r for r in await session.scalars(select(ReportSnapshot).where(
        ReportSnapshot.key.in_(selected | aggregate_keys)))} if selected else {}
    payloads = {key: copy.deepcopy(snapshots[key].payload) if key in snapshots else
                {name: {} for name in SECTIONS} for key in selected}
    aggregates = {key: copy.deepcopy(snapshots[key].payload) if key in snapshots else {"campaigns": {}} for key in aggregate_keys}
    touched = set()
    def campaign(at, ident, kind=None):
        key = aggregate_prefix(settings, realm) + at.astimezone(MOSCOW).date().isoformat()
        return aggregates[key]["campaigns"].setdefault(str(ident), {
            "campaign_id": ident, "kind": kind or "unknown", "cohorts": {}, **dict.fromkeys(NOTICE_FIELDS, 0)})
    def recipient_delta(at, old, new):
        row = campaign(at, new["campaign_id"], new["kind"])
        row["kind"] = new["kind"]
        before, old_cohort = recipient_counts(old)
        after, new_cohort = recipient_counts(new)
        for field in NOTICE_FIELDS:
            row[field] += after[field] - before[field]
        for sign, cohort in ((-1, old_cohort), (1, new_cohort)):
            if cohort:
                key, values = cohort
                totals = row["cohorts"].setdefault(key, [0, 0, 0])
                row["cohorts"][key] = [a + sign * b for a, b in zip(totals, values, strict=True)]
                if not any(row["cohorts"][key]):
                    del row["cohorts"][key]
    for at, section, ident, value in entries:
        key, ident = fact_key(at, section, ident, value), str(ident)
        payload = payloads[key]
        touched.add(key)
        old = payload[section].get(ident, {})
        if section == "tasks":
            item = payload[section].setdefault(ident, {"opens": {}, "checks": {}, "errors": {}, "rewards": {}})
            kind, customer, amount = value
            item[kind][str(customer)] = amount
            continue
        if section == "recipients":
            value = {**value, "paid_orders": old.get("paid_orders", 0),
                     **{flag: bool(value.get(flag) or old.get(flag)) for flag in ("opted_out", "blocked")}}
            recipient_delta(at, old, value)
        elif section == "orders":
            before, after = order_counts(old), order_counts(value)
            row = campaign(at, value["campaign_id"])
            for field in NOTICE_FIELDS:
                row[field] += after[field] - before[field]
            recipient_key = fact_key(at, "recipients", value["recipient_id"])
            recipient_payload = payloads[recipient_key]["recipients"]
            recipient_id = str(value["recipient_id"])
            if recipient_id in recipient_payload:
                previous = recipient_payload[recipient_id]
                updated = {**previous, "paid_orders": previous.get("paid_orders", 0) + after["orders_paid"] - before["orders_paid"]}
                recipient_delta(at, previous, updated)
                recipient_payload[recipient_id] = updated
                touched.add(recipient_key)
        elif section == "actions":
            if old:
                campaign(at, old["campaign_id"])[old["kind"]] -= 1
            campaign(at, value["campaign_id"])[value["kind"]] += 1
        payload[section][ident] = value
    for key, payload in {**{k: payloads[k] for k in touched}, **aggregates}.items():
        if len(json.dumps(payload, separators=(",", ":")).encode()) > MAX_BYTES:
            raise ValueError("engagement_daily_working_set_limit")
        if key in payloads and sum(len(items) for items in payload.values()) > MAX_ENTRIES:
            raise ValueError("engagement_daily_working_set_limit")
        row = snapshots.get(key)
        if row is None:
            session.add(ReportSnapshot(key=key, parameters={}, payload=payload, collected_at=now, retry_after=now))
        else:
            row.payload, row.collected_at = payload, now


async def record_events(session, rows, now):
    settings = session.info.get("transport_settings")
    if not enabled(settings):
        return
    relevant = [r for r in rows if r.kind in {"task_open", "task_check", "task_error", "delivery"}]
    if not relevant:
        return
    customers = {r.customer_id for r in relevant}
    first, last = min(r.at for r in relevant), max(r.at for r in relevant)
    recipients = await click_candidates(session, settings, customers, first, last)
    by_customer = defaultdict(list)
    for recipient, at in recipients:
        by_customer[recipient.customer_id].append((recipient, at))
    for realm in (False, True):
        entries = []
        for row in relevant:
            if row.is_test != realm:
                continue
            task = row.data.get("task_id")
            if row.kind.startswith("task_") and type(task) is int and task > 0:
                field = {"task_open": "opens", "task_check": "checks", "task_error": "errors"}[row.kind]
                entries.append((row.at, "tasks", task, (field, row.customer_id, 1)))
            if row.kind == "delivery":
                recipient = next((p for p, at in by_customer[row.customer_id] if p.is_test == realm
                                  and at <= row.at <= at + timedelta(hours=24)), None)
                if recipient:
                    entries.append((recipient.created_at, "actions", row.id, {
                        "recipient_id": recipient.id, "campaign_id": recipient.campaign_id,
                        "customer_id": row.customer_id, "kind": "video_deliveries"}))
        await apply(session, settings, realm, entries, now)


async def record_finance(session, values, now=None):
    settings = session.info.get("transport_settings")
    if not enabled(settings) or not values["id"].startswith("order:"):
        return
    at = now or utcnow()
    order_id = values["id"].removeprefix("order:")
    attribution = await session.get(CampaignAttribution, order_id)
    recipient = await session.get(CampaignRecipient, attribution.recipient_id) if attribution else None
    if not recipient or recipient.interface_bot_id != settings.interface_bot_id or recipient.is_test != values["is_test"]:
        return
    refund = await session.scalar(select(ReferralSale.refunded_amount).where(ReferralSale.order_id == order_id))
    fact = {k: values.get(k) for k in ("customer_id", "status", "payment_status", "invoice_created", "rub_cents", "usd_cents", "stars")}
    fact.update(recipient_id=recipient.id, campaign_id=recipient.campaign_id,
                created_at=stamp(values["created_at"]), paid_at=stamp(values["paid_at"]),
                clicked_at=stamp(attribution.clicked_at), refund=refund or 0)
    campaign = await session.get(Campaign, recipient.campaign_id)
    await apply(session, settings, recipient.is_test, [
        (recipient.created_at, "recipients", recipient.id, recipient_fact(recipient, campaign.kind)),
        (recipient.created_at, "orders", order_id, fact)], at)


def recipient_fact(row, kind, *, opted_out=False):
    fact = {key: getattr(row, key) for key in ("campaign_id", "customer_id", "status", "template_id", "target")}
    fact.update(kind=kind, created_at=stamp(row.created_at), sent_at=stamp(row.sent_at),
                clicked_at=stamp(row.clicked_at), last_clicked_at=stamp(row.last_clicked_at),
                attempted_at=stamp(row.attempted_at), message_id=row.message_id,
                opted_out=opted_out, blocked=row.error_code == "telegram_forbidden")
    return fact


async def collect_pending(session, settings, now, behavior_coverage):
    if not enabled(settings):
        return
    realm = settings.payment_environment == "test"
    changes = list(await session.scalars(select(CampaignChange).where(
        CampaignChange.interface_bot_id == settings.interface_bot_id, CampaignChange.is_test == realm,
        CampaignChange.processed_at.is_(None)).order_by(CampaignChange.id).limit(500)))
    ids = {c.recipient_id for c in changes}
    recipients = list(await session.scalars(select(CampaignRecipient).where(CampaignRecipient.id.in_(ids)))) if ids else []
    campaigns = {c.id: c.kind for c in await session.scalars(select(Campaign).where(
        Campaign.id.in_({r.campaign_id for r in recipients})))} if recipients else {}
    entries = []
    for row in recipients:
        fact = recipient_fact(row, campaigns[row.campaign_id],
                              opted_out=any(c.recipient_id == row.id and c.event == "optout" for c in changes))
        entries.append((row.created_at, "recipients", row.id, fact))
    claims = list((await session.execute(select(TaskChannelClaim, Customer.is_test).join(
        Customer, Customer.id == TaskChannelClaim.customer_id).join(Task, Task.id == TaskChannelClaim.task_id).where(
        TaskChannelClaim.analytics_processed_at.is_(None), Task.channel_bot_id == settings.interface_bot_id,
        Customer.is_test == realm).order_by(TaskChannelClaim.claimed_at, TaskChannelClaim.customer_id,
                                           TaskChannelClaim.channel_id).limit(500))).all())
    clicks = await click_candidates(session, settings, {c.customer_id for c, _ in claims},
        min(c.claimed_at for c, _ in claims), max(c.claimed_at for c, _ in claims), realm) if claims else []
    for claim, _ in claims:
        entries.append((claim.claimed_at, "tasks", claim.task_id, ("rewards", claim.customer_id, claim.reward)))
        recipient = next((r for r, at in clicks if r.customer_id == claim.customer_id
                          and at <= claim.claimed_at <= at + timedelta(hours=24)), None)
        if recipient:
            entries.append((recipient.created_at, "actions", f"claim:{claim.customer_id}:{claim.channel_id}", {
                "recipient_id": recipient.id, "campaign_id": recipient.campaign_id,
                "customer_id": claim.customer_id, "kind": "task_completions"}))
    await apply(session, settings, realm, entries, now)
    for change in changes:
        change.processed_at = now
    for claim, _ in claims:
        claim.analytics_processed_at = now
    await session.flush()
    pending = await session.scalar(select(CampaignChange.id).where(CampaignChange.processed_at.is_(None),
        CampaignChange.interface_bot_id == settings.interface_bot_id, CampaignChange.is_test == realm).limit(1))
    claim_pending = await session.scalar(select(TaskChannelClaim.customer_id).join(Task).join(
        Customer, Customer.id == TaskChannelClaim.customer_id).where(
        TaskChannelClaim.analytics_processed_at.is_(None), Task.channel_bot_id == settings.interface_bot_id,
        Customer.is_test == realm).limit(1))
    key = status_key(settings, realm)
    status = await session.get(ReportSnapshot, key)
    began = (status.payload or {}).get("tracking_since") if status else None
    finance_pending = await session.scalar(select(AnalyticsFinanceChange.id).limit(1))
    financial_cursor = await session.get(ReportSnapshot, "circles:finance:backfill")
    financial_complete = bool(financial_cursor and (financial_cursor.payload or {}).get("orders_done")
                              and finance_pending is None)
    status_payload = {"tracking_since": began or now.isoformat(), "behavior": behavior_coverage.get("state") == "complete",
                      "durable": pending is None and claim_pending is None,
                      "financial": financial_complete,
                      "behavior_details": behavior_coverage, "scope": "current_bot", "source_at": now.isoformat()}
    if status is None:
        session.add(ReportSnapshot(key=key, parameters={}, payload=status_payload, collected_at=now, retry_after=now))
    else:
        status.payload, status.collected_at = status_payload, now
    cutoff = prefix(settings, realm) + (now - timedelta(days=180)).astimezone(MOSCOW).date().isoformat()
    expired = select(ReportSnapshot.key).where(ReportSnapshot.key >= prefix(settings, realm) + "0000",
        ReportSnapshot.key < cutoff).order_by(ReportSnapshot.key).limit(500)
    await session.execute(delete(ReportSnapshot).where(ReportSnapshot.key.in_(expired)))
    expired_summaries = select(ReportSnapshot.key).where(
        ReportSnapshot.key >= aggregate_prefix(settings, realm) + "0000",
        ReportSnapshot.key < aggregate_prefix(settings, realm) + (now - timedelta(days=180)).astimezone(MOSCOW).date().isoformat()
        ).order_by(ReportSnapshot.key).limit(500)
    await session.execute(delete(ReportSnapshot).where(ReportSnapshot.key.in_(expired_summaries)))
    expired_changes = select(CampaignChange.id).where(CampaignChange.processed_at.is_not(None),
        CampaignChange.at < now - timedelta(days=30)).order_by(CampaignChange.id).limit(500)
    await session.execute(delete(CampaignChange).where(CampaignChange.id.in_(expired_changes)))
    return max(len(changes), len(claims))


def parse(value):
    return datetime.fromisoformat(value) if value else None


def task_report(payloads):
    tasks = {}
    for payload in payloads:
        for ident, data in payload.get("tasks", {}).items():
            row = tasks.setdefault(ident, {"opens": {}, "checks": {}, "errors": {}, "rewards": {}})
            for kind, customers in data.items():
                row[kind].update(customers)
    items = [{"task_id": int(ident), **{kind: len(data[kind]) for kind in ("opens", "checks", "errors")},
              "rewarded": len(data["rewards"]), "issued_views": sum(data["rewards"].values())}
             for ident, data in sorted(tasks.items(), key=lambda pair: int(pair[0]))]
    return items, {kind: sum(row[kind] for row in items) for kind in TASK_FIELDS}


def notice_report(payloads, now):
    recipients, orders, actions = {}, {}, {}
    for payload in payloads:
        recipients.update(payload.get("recipients", {}))
        orders.update(payload.get("orders", {}))
        actions.update(payload.get("actions", {}))
    groups, mature, paid_recipients = {}, defaultdict(set), defaultdict(set)
    for ident, recipient in recipients.items():
        campaign = recipient["campaign_id"]
        row = groups.setdefault(campaign, {"campaign_id": campaign, "kind": recipient["kind"], **dict.fromkeys(NOTICE_FIELDS, 0)})
        row["eligible"] += 1
        confirmed = recipient["status"] == "sent" and recipient.get("sent_at") and recipient.get("message_id")
        state = "queued" if recipient["status"] == "scheduled" else recipient["status"]
        row["unknown" if state == "sent" and not confirmed else state] += 1
        row["clicked"] += int(bool(confirmed and recipient.get("clicked_at")))
        row["unknown_clicks"] += int(bool(not confirmed and recipient.get("clicked_at")))
        row["opted_out"] += int(bool(recipient.get("opted_out")))
        row["delivery_unavailable"] += int(bool(recipient.get("blocked")))
        # A repeat click must not reset an already observed recipient cohort.
        clicked = parse(recipient.get("clicked_at"))
        row["immature"] += int(bool(clicked and clicked + timedelta(hours=24) > now))
        if confirmed and clicked and clicked + timedelta(hours=24) <= now:
            mature[campaign].add(ident)
    for order in orders.values():
        row = groups.get(order["campaign_id"])
        if row is None:
            continue
        clicked, created, paid = (parse(order.get(k)) for k in ("clicked_at", "created_at", "paid_at"))
        if not clicked or not created or not clicked <= created <= clicked + timedelta(hours=24):
            continue
        row["orders_created"] += 1
        if paid and clicked <= paid <= clicked + timedelta(hours=24) and order["payment_status"] in {"paid", "refunded"}:
            row["orders_paid"] += 1
            paid_recipients[order["campaign_id"]].add(str(order["recipient_id"]))
            row["refunds"] += int(order["payment_status"] == "refunded" or order.get("refund", 0) > 0)
            for key in ("rub_cents", "usd_cents", "stars"):
                amount = order.get(key) or 0
                refunded = order.get("refund", 0) if amount else 0
                row[key] += max(0, amount - (amount if order["payment_status"] == "refunded" else refunded))
    for action in actions.values():
        if action["campaign_id"] in groups:
            groups[action["campaign_id"]][action["kind"]] += 1
    items = [groups[key] for key in sorted(groups)]
    for row in items:
        row["ctr"] = ratio(row["clicked"], row["sent"])
        row["purchase_conversion"] = ratio(len(mature[row["campaign_id"]] & paid_recipients[row["campaign_id"]]),
                                           len(mature[row["campaign_id"]]))
    summary = {kind: sum(row[kind] for row in items) for kind in NOTICE_FIELDS}
    summary["ctr"] = ratio(summary["clicked"], summary["sent"])
    summary["purchase_conversion"] = ratio(sum(len(mature[key] & paid_recipients[key]) for key in groups),
                                           sum(len(mature[key]) for key in groups))
    return items, summary


def prepared_notice_report(payloads, now):
    groups = {}
    for payload in payloads:
        for ident, value in payload.get("campaigns", {}).items():
            row = groups.setdefault(ident, {"campaign_id": value["campaign_id"], "kind": value["kind"],
                                           "mature": 0, "mature_paid": 0, **dict.fromkeys(NOTICE_FIELDS, 0)})
            for field in NOTICE_FIELDS:
                row[field] += value.get(field, 0)
            for hour, (all_clicked, confirmed, paid) in value.get("cohorts", {}).items():
                if parse(hour) + timedelta(hours=25) <= now:
                    row["mature"] += confirmed
                    row["mature_paid"] += paid
                else:
                    row["immature"] += all_clicked
    items = [groups[key] for key in sorted(groups, key=int)]
    for row in items:
        row["ctr"] = ratio(row["clicked"], row["sent"])
        row["purchase_conversion"] = ratio(row["mature_paid"], row["mature"])
    summary = {field: sum(row[field] for row in items) for field in NOTICE_FIELDS}
    summary["ctr"] = ratio(summary["clicked"], summary["sent"])
    summary["purchase_conversion"] = ratio(sum(row["mature_paid"] for row in items), sum(row["mature"] for row in items))
    for row in items:
        del row["mature"], row["mature_paid"]
    return items, summary


async def report(session, settings, section, realm, period="since", since=None, until=None, now=None):
    now = now or utcnow()
    start, end = bounds(period, since, until, now)
    if (end - start).days >= 90:
        raise HTTPException(422, "Выберите период не более 90 дней")
    key = prefix(settings, realm) if section == "tasks" else aggregate_prefix(settings, realm)
    status = await session.get(ReportSnapshot, status_key(settings, realm))
    source = (status.payload or {}) if status else {}
    projection = ReportSnapshot.payload["tasks"] if section == "tasks" else ReportSnapshot.payload
    prepared = list((await session.execute(select(ReportSnapshot.key, func.octet_length(
        projection.cast(Text))).where(
        ReportSnapshot.key >= key + start.isoformat(), ReportSnapshot.key <= key + end.isoformat() + "~99")
        .order_by(ReportSnapshot.key).limit(91 * SHARDS + 1))).all())
    limited = len(prepared) > 91 * SHARDS or sum(size or 0 for _, size in prepared) > MAX_BYTES
    rows = list(await session.scalars(select(projection).where(ReportSnapshot.key.in_([k for k, _ in prepared]))
        .order_by(ReportSnapshot.key))) if prepared and not limited else []
    payloads = [{"tasks": row or {}} if section == "tasks" else row or {} for row in rows]
    source_at = parse(source.get("source_at"))
    began = parse(source.get("tracking_since"))
    behavior = bool(source.get("behavior")) and not limited
    durable = bool(source.get("durable")) and not limited
    financial = bool(source.get("financial")) and not limited
    period_complete = bool(began and began <= datetime.combine(start, datetime.min.time(), MOSCOW))
    coverage = {"state": "complete" if period_complete and behavior and durable and (section == "tasks" or financial) else "partial" if source else "unknown",
                "behavior": behavior, "durable": durable, "financial": financial, "tracking_since": stamp(began),
                "period_complete": period_complete,
                "reason": "Слишком большой период: сократите диапазон; данные не потеряны" if limited else "Только наблюдаемые события; пропуски истории не восстанавливаются",
                "audience": "Выбранные адресаты кампаний; доступность проверяется перед отправкой, это не вся база"}
    if section == "tasks":
        items, summary = task_report(payloads)
        names = {t.id: t.title for t in await session.scalars(select(Task).where(Task.id.in_([r["task_id"] for r in items])).limit(5001))} if items else {}
        for row in items:
            row.update(title=names.get(row["task_id"], f"Задание {row['task_id']}"), channel_title=names.get(row["task_id"]))
        if not behavior:
            for row in [summary, *items]:
                row.update(opens=None, checks=None, errors=None)
        if not durable:
            for row in [summary, *items]:
                row.update(rewarded=None, issued_views=None)
    else:
        items, summary = prepared_notice_report(payloads, source_at or now)
        if not durable:
            for row in [summary, *items]:
                for field in NOTICE_FIELDS:
                    row[field] = None
                row["ctr"] = {"numerator": None, "denominator": None, "percent": None}
                row["purchase_conversion"] = {"numerator": None, "denominator": None, "percent": None}
        if not behavior:
            for row in [summary, *items]:
                row["video_deliveries"] = None
        if not financial:
            for row in [summary, *items]:
                for field in ("orders_created", "orders_paid", "refunds", "rub_cents", "usd_cents", "stars"):
                    row[field] = None
                row["purchase_conversion"] = {"numerator": None, "denominator": None, "percent": None}
    return {"source_at": stamp(source_at), "collected_at": stamp(status.collected_at) if status else None,
            "stale": source_at is None or now - source_at > timedelta(minutes=20), "since": str(start), "until": str(end),
            "coverage": coverage, "summary": summary, "items": items,
            "definitions": {"period": "Задания — сутки события по Москве; уведомления — дата включения получателя в кампанию",
                "ctr": "Уникальные подтверждённые переходы среди тех же получателей / подтверждённые Telegram отправки",
                "orders": "Заказ создан после последнего проверенного перехода и оплачен за 24 часа; связь, не доказанный эффект",
                "conversion": "Получатели с первым переходом: полные 24 часа проверяются для всей часовой когорты; повторный переход не обнуляет оплату",
                "delivery": "Принято Telegram не означает прочтение или воспроизведение; переходы после неизвестной доставки отдельно"}}


@router.get("/analytics/tasks")
@router.get("/analytics/notifications")
async def endpoint(request: Request, admin: AdminDep, session: SessionDep, settings: SettingsDep,
                   is_test: bool = False, period: str = "since", since: date | None = None, until: date | None = None):
    section = request.url.path.rsplit("/", 1)[-1]
    return await report(session, settings, section, is_test, period, since, until)
