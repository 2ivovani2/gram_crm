import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event, func, select
from test_circles import context
from test_team import admin_headers

from gramly_partners import circles_engagement_analytics as analytics
from gramly_partners.auth import resource_permission
from gramly_partners.circles_admin import router
from gramly_partners.circles_campaign_models import (
    Campaign,
    CampaignChange,
    CampaignRecipient,
    CampaignTemplate,
)
from gramly_partners.circles_models import Customer, Task, TaskChannelClaim
from gramly_partners.maintenance import ReportSnapshot
from gramly_partners.models import utcnow


def test_task_unique_customers_across_days_and_reward_deduplication():
    values = {"opens": {"1": 1}, "checks": {"1": 1}, "errors": {}, "rewards": {"1": 5}}
    items, summary = analytics.task_report([{"tasks": {"7": values}}, {"tasks": {"7": values}}])
    assert items == [{"task_id": 7, "opens": 1, "checks": 1, "errors": 0, "rewarded": 1, "issued_views": 5}]
    assert summary == {"opens": 1, "checks": 1, "errors": 0, "rewarded": 1, "issued_views": 5}


def recipient(ident, status, now, clicked=True):
    return {"campaign_id": ident, "customer_id": ident, "kind": "task", "status": status,
            "created_at": now.isoformat(), "clicked_at": now.isoformat() if clicked else None,
            "sent_at": now.isoformat() if status == "sent" else None,
            "message_id": ident if status == "sent" else None}


def test_ctr_excludes_unknown_delivery_clicks_and_marks_immature_cohorts():
    now = datetime(2026, 12, 1, 21, tzinfo=UTC)
    payload = {"recipients": {"1": recipient(1, "sent", now), "2": recipient(2, "unknown", now)}}
    items, summary = analytics.notice_report([payload], now)
    assert summary["ctr"] == {"numerator": 1, "denominator": 1, "percent": 100.0}
    assert summary["unknown_clicks"] == 1 and summary["immature"] == 2
    assert items[1]["ctr"]["percent"] is None


def test_sent_without_delivery_proof_is_unknown_and_later_click_is_separate_window():
    now = datetime(2026, 12, 1, 21, tzinfo=UTC)
    unproved = recipient(1, "sent", now)
    unproved["message_id"] = None
    confirmed = recipient(2, "sent", now)
    confirmed["last_clicked_at"] = (now + timedelta(days=2)).isoformat()
    order = {"campaign_id": 2, "recipient_id": 2, "clicked_at": now.isoformat(),
             "created_at": now.isoformat(), "paid_at": now.isoformat(), "payment_status": "paid", "stars": 7}
    _, summary = analytics.notice_report([{"recipients": {"1": unproved, "2": confirmed},
                                          "orders": {"old": order}}], now + timedelta(days=4))
    assert summary["sent"] == 1 and summary["unknown"] == 1
    assert summary["ctr"]["denominator"] == 1
    assert summary["purchase_conversion"]["numerator"] == 1


def test_order_attribution_window_currency_and_refund_are_not_recounted():
    now = datetime(2026, 12, 1, 21, tzinfo=UTC)
    def order(currency, amount, *, refund=0, status="paid", hours=1):
        return {"campaign_id": 1, "recipient_id": 1, "clicked_at": now.isoformat(),
                "created_at": (now + timedelta(minutes=5)).isoformat(),
                "paid_at": (now + timedelta(hours=hours)).isoformat(), "payment_status": status,
                "refund": refund, currency: amount}
    first = {"recipients": {"1": recipient(1, "sent", now)}, "orders": {
        "rub": order("rub_cents", 10000), "usd": order("usd_cents", 400),
        "late": order("usd_cents", 900, hours=25), "stars": order("stars", 7)}}
    corrected = {"orders": {"rub": order("rub_cents", 10000, refund=2000),
                            "stars": order("stars", 7, status="refunded")}}
    _, summary = analytics.notice_report([first, corrected], now + timedelta(days=2))
    assert summary["orders_created"] == 4 and summary["orders_paid"] == 3
    assert summary["refunds"] == 2
    assert (summary["rub_cents"], summary["usd_cents"], summary["stars"]) == (8000, 400, 0)
    assert summary["immature"] == 0


async def seed(app):
    sessions, settings, _ = context(app)
    settings.circles_tasks_enabled = settings.circles_campaigns_enabled = True
    now = utcnow()
    async with sessions() as session, session.begin():
        user = Customer(id=301, telegram_id=301, is_test=True, interface_bot_id=settings.interface_bot_id)
        task = Task(title="Тестовый канал", kind="channel", target=1, reward_kind="views", reward=5,
                    published=True, is_test=True, channel_id=-100123, channel_bot_id=settings.interface_bot_id,
                    channel_check_status="ready", channel_url="https://t.me/local_test")
        template = CampaignTemplate(id=1, kind="task", message="Тест", enabled=True)
        campaign = Campaign(interface_bot_id=settings.interface_bot_id, is_test=True, kind="task", ready_at=now)
        session.add_all([user, task, template, campaign])
        await session.flush()
        row = CampaignRecipient(campaign_id=campaign.id, customer_id=user.id, interface_bot_id=settings.interface_bot_id,
            is_test=True, template_id=1, target=f"task:{task.id}", status="sent", sent_at=now,
            clicked_at=now, message_id=100, created_at=now)
        session.add(row)
        await session.flush()
        session.add_all([CampaignChange(interface_bot_id=settings.interface_bot_id, is_test=True,
            campaign_id=campaign.id, recipient_id=row.id, event="sent"),
            TaskChannelClaim(customer_id=user.id, channel_id=-100123, task_id=task.id, reward=5, claimed_at=now)])
        return sessions, settings, task.id, row.id, now


@pytest.mark.asyncio
async def test_incremental_durable_claims_changes_and_repeat_collection(app):
    sessions, settings, task_id, _, now = await seed(app)
    async with sessions() as session, session.begin():
        await analytics.collect_pending(session, settings, now, {"state": "complete"})
    async with sessions() as session, session.begin():
        await analytics.collect_pending(session, settings, now + timedelta(minutes=15), {"state": "complete"})
    async with sessions() as session:
        data = await analytics.report(session, settings, "tasks", True, "today", now=now)
        notices = await analytics.report(session, settings, "notifications", True, "today", now=now)
        assert data["summary"]["issued_views"] == 5 and data["summary"]["rewarded"] == 1
        assert data["items"][0]["task_id"] == task_id and data["items"][0]["title"] == "Тестовый канал"
        assert notices["summary"]["sent"] == 1 and notices["summary"]["task_completions"] == 1
        assert await session.scalar(select(CampaignChange.id).where(CampaignChange.processed_at.is_(None))) is None


@pytest.mark.asyncio
async def test_events_are_deduplicated_and_unknown_coverage_is_not_zero(app):
    sessions, settings, task_id, _, now = await seed(app)
    row = SimpleNamespace(id="same-delivery", kind="task_open", customer_id=301,
                          is_test=True, at=now, data={"task_id": task_id})
    async with sessions() as session, session.begin():
        await analytics.record_events(session, [row, row], now)
        await analytics.collect_pending(session, settings, now, {"state": "partial"})
    async with sessions() as session:
        data = await analytics.report(session, settings, "tasks", True, "today", now=now)
        assert data["summary"]["opens"] is None and data["summary"]["issued_views"] == 5
        prepared = list(await session.scalars(select(ReportSnapshot).where(
            ReportSnapshot.key.startswith(analytics.prefix(settings, True)), ReportSnapshot.key != analytics.status_key(settings, True))))
        _, summary = analytics.task_report([r.payload for r in prepared])
        assert summary["opens"] == 1
        absent = await analytics.report(session, settings, "tasks", False, "today", now=now)
        assert absent["summary"]["rewarded"] is None and absent["stale"]


@pytest.mark.asyncio
async def test_snapshot_failure_rolls_back_source_processing_and_keeps_previous(app, monkeypatch):
    sessions, settings, _, _, now = await seed(app)
    monkeypatch.setattr(analytics, "MAX_BYTES", 1)
    with pytest.raises(ValueError, match="working_set"):
        async with sessions() as session, session.begin():
            await analytics.collect_pending(session, settings, now, {"state": "complete"})
    async with sessions() as session:
        assert await session.scalar(select(CampaignChange.processed_at)) is None
        assert await session.scalar(select(TaskChannelClaim.analytics_processed_at)) is None
        assert await session.get(ReportSnapshot, analytics.status_key(settings, True)) is None


@pytest.mark.asyncio
async def test_http_report_only_reads_prepared_snapshots_and_bounded_labels(app):
    sessions, settings, _, _, now = await seed(app)
    async with sessions() as session, session.begin():
        await analytics.collect_pending(session, settings, now, {"state": "complete"})
    statements = []
    def capture(connection, cursor, statement, parameters, context, many):
        statements.append(statement)
    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        async with sessions() as session:
            await analytics.report(session, settings, "notifications", True, "today", now=now)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert statements and all(s.lstrip().startswith("SELECT") for s in statements)
    assert all("partners_report_snapshot" in s for s in statements)


@pytest.mark.asyncio
async def test_real_api_routes_permissions_and_invalid_period(app, client):
    app.include_router(router)
    assert resource_permission("circles/analytics/tasks", "GET") == "analytics.view"
    assert resource_permission("circles/analytics/notifications", "GET") == "analytics.view"
    path = "/api/admin/v1/partners/circles/analytics/"
    assert (await client.get(path + "tasks")).status_code == 403
    for section in ("tasks", "notifications"):
        response = await client.get(path + section + "?period=today", headers=admin_headers())
        assert response.status_code == 200, response.text
        assert response.json()["stale"] and response.json()["coverage"]["state"] == "unknown"
        assert (await client.get(path + section + "?period=bad", headers=admin_headers())).status_code == 422


@pytest.mark.asyncio
async def test_late_journal_insert_with_lower_id_is_processed(app):
    sessions, settings, _, recipient_id, now = await seed(app)
    async with sessions() as session, session.begin():
        await analytics.collect_pending(session, settings, now, {"state": "complete"})
    async with sessions() as session, session.begin():
        recipient = await session.get(CampaignRecipient, recipient_id)
        session.add(CampaignChange(id=0, interface_bot_id=settings.interface_bot_id, is_test=True,
            campaign_id=recipient.campaign_id, recipient_id=recipient_id, event="optout"))
    async with sessions() as session, session.begin():
        await analytics.collect_pending(session, settings, now + timedelta(minutes=15), {"state": "complete"})
    async with sessions() as session:
        data = await analytics.report(session, settings, "notifications", True, "today", now=now)
        assert data["summary"]["opted_out"] == 1
        assert (await session.get(CampaignChange, 0)).processed_at is not None


@pytest.mark.asyncio
async def test_delayed_events_use_last_click_at_event_time_not_newer_snapshot(app):
    sessions, settings, _, recipient_id, now = await seed(app)
    historical = now + timedelta(hours=1)
    async with sessions() as session, session.begin():
        row = await session.get(CampaignRecipient, recipient_id)
        row.last_clicked_at = now + timedelta(hours=3)
        session.add(CampaignChange(interface_bot_id=settings.interface_bot_id, is_test=True,
            campaign_id=row.campaign_id, recipient_id=row.id, event="click_repeat", at=historical,
            data={"last_clicked_at": historical.isoformat()}))
    event_time = now + timedelta(hours=2)
    async with sessions() as session:
        candidates = await analytics.click_candidates(session, settings, {301}, event_time, event_time, True)
        eligible = [(r.id, at) for r, at in candidates if at <= event_time]
        assert eligible[0] == (recipient_id, historical)


@pytest.mark.asyncio
async def test_compact_campaign_report_handles_facts_larger_than_http_budget(app, monkeypatch):
    sessions, settings, _, _, now = await seed(app)
    async with sessions() as session, session.begin():
        await analytics.collect_pending(session, settings, now, {"state": "complete"})
    monkeypatch.setattr(analytics, "MAX_BYTES", 16 * 1024)
    entries = [(now, "recipients", i, {**recipient(1, "sent", now), "customer_id": i,
                "target": "task:1", "template_id": 1}) for i in range(1000, 1500)]
    async with sessions() as session, session.begin():
        await analytics.apply(session, settings, True, entries, now)
    async with sessions() as session:
        data = await analytics.report(session, settings, "notifications", True, "today", now=now)
        assert data["summary"]["sent"] == 501 and data["summary"]["clicked"] == 501
        assert data["summary"]["ctr"]["percent"] == 100
        fact_size = await session.scalar(select(func.sum(func.octet_length(ReportSnapshot.payload.cast(analytics.Text))))
            .where(ReportSnapshot.key.startswith(analytics.prefix(settings, True))))
        assert fact_size > analytics.MAX_BYTES
        aggregate = await session.get(ReportSnapshot, analytics.aggregate_prefix(settings, True) + now.astimezone(analytics.MOSCOW).date().isoformat())
        assert len(json.dumps(aggregate.payload)) < 2048


@pytest.mark.asyncio
async def test_prepared_finance_deltas_keep_unique_conversion_after_repeat_click(app):
    sessions, settings, _, recipient_id, now = await seed(app)
    async with sessions() as session, session.begin():
        await analytics.collect_pending(session, settings, now, {"state": "complete"})
        row = await session.get(CampaignRecipient, recipient_id)
        fact = {"campaign_id": row.campaign_id, "recipient_id": row.id, "clicked_at": now.isoformat(),
                "created_at": now.isoformat(), "paid_at": now.isoformat(), "payment_status": "paid", "rub_cents": 10000}
        entries = [(now, "orders", "order1", fact), (now, "orders", "order2", fact)]
        await analytics.apply(session, settings, True, entries, now)
        await analytics.apply(session, settings, True, entries, now)
        row.last_clicked_at = now + timedelta(hours=2)
        await analytics.apply(session, settings, True, [(now, "recipients", row.id,
            analytics.recipient_fact(row, "task")), (now, "orders", "order1", {**fact, "refund": 2000})], now)
    async with sessions() as session:
        key = analytics.aggregate_prefix(settings, True) + now.astimezone(analytics.MOSCOW).date().isoformat()
        snapshot = await session.get(ReportSnapshot, key)
        _, summary = analytics.prepared_notice_report([snapshot.payload], now + timedelta(days=2))
        assert summary["orders_paid"] == 2 and summary["rub_cents"] == 18000 and summary["refunds"] == 1
        assert summary["purchase_conversion"] == {"numerator": 1, "denominator": 1, "percent": 100.0}


@pytest.mark.asyncio
async def test_collector_drains_more_than_one_journal_batch_within_existing_budget(app, monkeypatch):
    from gramly_partners import circles_analytics_collect as collector
    from gramly_partners import worker
    sessions, settings, _, recipient_id, now = await seed(app)
    settings.circles_analytics_enabled = True
    async with sessions() as session, session.begin():
        row = await session.get(CampaignRecipient, recipient_id)
        session.add_all([CampaignChange(interface_bot_id=settings.interface_bot_id, is_test=True,
            campaign_id=row.campaign_id, recipient_id=row.id, event="sent") for _ in range(3000)])
    async def healthy(*_):
        return False
    monkeypatch.setattr(worker, "hello_busy", healthy)
    def response(request):
        query = request.url.params["query"]
        result = [{"value": [1, "0"]}] if "partners_hello_paused" in query else []
        return httpx.Response(200, json={"status": "success", "data": {"result": result}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        assert await collector.collect(sessions, client, settings, now=now)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(CampaignChange).where(
            CampaignChange.processed_at.is_(None))) == 0
        data = await analytics.report(session, settings, "notifications", True, "today", now=now)
        assert data["summary"]["sent"] == 1
