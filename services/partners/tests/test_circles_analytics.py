import asyncio
import json
import statistics
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from test_circles import catalog, context, tap
from test_team import admin_headers

from gramly_partners import circles_analytics as analytics
from gramly_partners import circles_analytics_collect as collector
from gramly_partners.auth import resource_permission
from gramly_partners.circles_admin import router
from gramly_partners.circles_analytics_models import (
    AnalyticsDay,
    AnalyticsEvent,
    AnalyticsFinance,
    AnalyticsFinanceChange,
    AnalyticsFinanceTotal,
    AnalyticsOpenDay,
    AnalyticsPerson,
)
from gramly_partners.circles_models import Author, Clip, ClipAccess, Customer, Order
from gramly_partners.maintenance import ReportSnapshot
from gramly_partners.models import IdempotencyRecord, Media, utcnow

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def empty_buffer(monkeypatch):
    monkeypatch.setattr(analytics, "queue", deque())
    monkeypatch.setattr(analytics, "size", 0)
    monkeypatch.setattr(analytics, "omitted", 0)


async def test_events_are_post_commit_and_rollback_never_records_activity(app):
    sessions, settings, keys = context(app)
    settings.circles_analytics_enabled = settings.circles_direct_sales = True
    async with sessions() as session:
        await session.begin()
        from gramly_partners.circles_bot import handle
        payload = {"message": {"message_id": 1, "chat": {"id": 301, "type": "private"},
                               "from": {"id": 301}, "text": "/start"}}
        await handle(session, settings, keys, SimpleNamespace(created_at=utcnow(), id=71), payload)
        assert not analytics.queue
        await session.rollback()
    assert not analytics.queue
    await tap(sessions, settings, keys, 301)
    assert {row[0]["kind"] for row in analytics.queue} == {"new", "active"}
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(AnalyticsEvent)) == 0
    await analytics.flush(sessions)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(AnalyticsEvent)) == 2


async def test_deduplication_repeated_rollup_and_trial_source(app):
    sessions, settings, keys = context(app)
    settings.circles_analytics_enabled = settings.circles_direct_sales = True
    clip, _, _, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    await tap(sessions, settings, keys, 301, f"clip:{clip}")
    await tap(sessions, settings, keys, 301, f"clip:{clip}")
    original = list(analytics.queue)
    analytics.queue.extend(original)
    analytics.size *= 2
    await analytics.flush(sessions)
    async with sessions() as session, session.begin():
        assert await collector.roll_events(session, utcnow()) == len(original)
    async with sessions() as session, session.begin():
        assert await collector.roll_events(session, utcnow()) == 0
        person = await session.scalar(select(AnalyticsPerson))
        days = list(await session.scalars(select(AnalyticsDay)))
        assert person.first_seen is not None
        assert sum(r.counts.get("trial", 0) for r in days) == 1
        assert await session.scalar(select(func.count()).select_from(AnalyticsOpenDay)) == 1
        assert sum(r.counts.get("view", 0) for r in days) == 2
        assert await session.scalar(select(Customer.trial_remaining)) == 1


async def test_buffer_is_bounded_without_any_database_or_network_work():
    session = SimpleNamespace(info={"circles_analytics_enabled": True})
    user = SimpleNamespace(id=1, is_test=False)
    for i in range(5002):
        analytics.stage(session, user, "active", key=str(i), secret="never persisted")
    analytics.committed(SimpleNamespace(info=session.info, in_nested_transaction=lambda: False))
    assert len(analytics.queue) == 5000
    assert analytics.omitted == 2 and analytics.size < 4 * 1024 * 1024
    assert all(row["data"] == {} for row, _ in analytics.queue)


async def test_financial_journal_tracks_late_payment_refund_and_manual_grant_exactly_once(app):
    sessions, settings, keys = context(app)
    _, _, pack, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    now = utcnow()
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        order = Order(id="analytics-order", customer_id=user.id, pack_id=pack, kind="views", units=10,
                      provider="crypto_pay", price_cents=750, is_test=True, status="queued", expires_at=now+timedelta(hours=1))
        session.add(order)
        user_id = user.id
    async with sessions() as session, session.begin():
        order = await session.get(Order, "analytics-order")
        order.status, order.paid_at = "paid", now
    async with sessions() as session, session.begin():
        session.add(IdempotencyRecord(scope=f"circles:grant:test:{user_id}", key="opaque-key", request_hash="x",
                                     response={"units": 17, "reason": "not copied", "actor": "not copied"}))
    for _ in range(2):
        async with sessions() as session, session.begin():
            await collector.roll_finance(session, now)
    async with sessions() as session, session.begin():
        facts = list(await session.scalars(select(AnalyticsFinance)))
        assert len(facts) == 2
        assert sum(r.usd_cents for r in facts) == 750
        assert next(r for r in facts if r.provider == "manual_sbp").units == 17
        assert await session.scalar(select(func.count()).select_from(AnalyticsFinanceChange)) == 0
        (await session.get(Order, "analytics-order")).status = "refunded"
    async with sessions() as session, session.begin():
        await collector.roll_finance(session, now)
    async with sessions() as session:
        data = await collector.product_data(session, 7, True, utcnow())
        assert data["overview"]["usd_cents"] == 0
        assert data["overview"]["refund_usd_cents"] == 750
        assert data["overview"]["manual_views"] == 17
        total = await session.scalar(select(AnalyticsFinanceTotal))
        assert total.paid == total.usd_cents == total.stars == total.review == 0


async def test_moscow_cohorts_maturity_and_live_test_separation(app):
    sessions = app.state.sessions
    now = datetime(2026, 11, 20, 10, tzinfo=UTC)
    # 22:30 UTC is already the next calendar day in Moscow.
    joined = datetime(2026, 11, 11, 22, 30, tzinfo=UTC)
    async with sessions() as session, session.begin():
        session.add_all([AnalyticsEvent(id="new", at=joined, customer_id=11, is_test=False, kind="new", data={}),
            AnalyticsEvent(id="return", at=joined+timedelta(days=1), customer_id=11, is_test=False, kind="active", data={}),
            AnalyticsEvent(id="test", at=joined, customer_id=12, is_test=True, kind="new", data={})])
    async with sessions() as session, session.begin():
        await collector.roll_events(session, now)
    async with sessions() as session:
        data = await collector.product_data(session, 30, False, now)
        cohort = data["content"]["cohorts"][0]
        assert cohort["date"] == "2026-11-12" and cohort["users"] == 1
        assert cohort["d1"]["percent"] == 100 and cohort["d7"]["percent"] == 0
        assert cohort["d30"] is None
        assert data["overview"]["new"] == 1


async def test_snapshot_http_is_permissioned_and_never_collects(app, client):
    app.include_router(router)
    assert resource_permission("circles/analytics/overview", "GET") == "analytics.view"
    assert (await client.get("/api/admin/v1/partners/circles/analytics/overview")).status_code == 403
    sessions = app.state.sessions
    now = utcnow()
    async with sessions() as session, session.begin():
        await collector.save(session, "circles:analytics:0:7:overview", {"data": {"active": 3}, "coverage": {"state": "partial"}}, now)
    statements = []
    engine = sessions.kw["bind"].sync_engine
    def track(_c, _cursor, statement, _params, _context, _many):
        statements.append(statement.lower())
    event.listen(engine, "before_cursor_execute", track)
    try:
        response = await client.get("/api/admin/v1/partners/circles/analytics/overview?days=7", headers=admin_headers())
        assert response.status_code == 200 and response.json()["data"] == {"active": 3}
        assert not any("circles_order" in sql or "circles_analytics_event" in sql for sql in statements)
        assert (await client.get("/api/admin/v1/partners/circles/analytics/overview?days=999", headers=admin_headers())).status_code == 422
    finally:
        event.remove(engine, "before_cursor_execute", track)


async def test_pressure_failure_skips_collection_without_opening_database(app, monkeypatch):
    settings = app.state.settings
    settings.circles_analytics_enabled = True
    async def busy(*_):
        return True
    from gramly_partners import worker
    monkeypatch.setattr(worker, "hello_busy", busy)
    def forbidden():
        raise AssertionError("A pressure failure must not contact PostgreSQL")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503))) as client:
        assert not await collector.collect(forbidden, client, settings)


async def test_collector_sql_deadline_cancels_work_and_preserves_previous_snapshot(app):
    sessions = app.state.sessions
    now = utcnow()
    async with sessions() as session, session.begin():
        await collector.save(session, "previous", {"data": 42}, now)
    with pytest.raises(DBAPIError):
        async with sessions() as session, session.begin():
            await collector.limits(session)
            await session.execute(text("SELECT pg_sleep(0.7)"))
    async with sessions() as session:
        assert (await session.get(ReportSnapshot, "previous")).payload == {"data": 42}


async def test_collector_limits_are_local_and_business_commits_keep_their_durability(app):
    query = text("""SELECT current_setting('synchronous_commit'), current_setting('statement_timeout'),
        current_setting('lock_timeout'), current_setting('idle_in_transaction_session_timeout'),
        current_setting('max_parallel_workers_per_gather'), current_setting('work_mem')""")
    async with app.state.sessions() as session:
        original = tuple((await session.execute(query)).one())
        await session.commit()
        async with session.begin():
            await collector.limits(session)
            assert tuple((await session.execute(query)).one()) == ("off", "500ms", "50ms", "5s", "0", "4MB")
        assert tuple((await session.execute(query)).one()) == original


async def test_collector_allows_bounded_python_work_between_queries(app):
    async with app.state.sessions() as session, session.begin():
        await collector.limits(session)
        await asyncio.sleep(1.2)
        assert await session.scalar(text("SELECT 1")) == 1


async def test_catalogue_counts_match_bot_visibility_and_partition_inactive_clips(app):
    sessions = app.state.sessions
    _, author_id, _, _ = await catalog(sessions)
    now = utcnow()
    async with sessions() as session, session.begin():
        hidden = Author(name="Hidden", gender="female", teaser="", profile="", published=False)
        session.add(hidden)
        await session.flush()
        for name, owner, published, archived in (("draft", author_id, None, None),
            ("archive", hidden.id, now, now), ("hidden", hidden.id, now, None),
            ("future", author_id, now + timedelta(days=1), None)):
            session.add(Media(id=name, storage_key=name, content_type="video/mp4", size_bytes=1, uploaded_by="test"))
            await session.flush()
            session.add(Clip(author_id=owner, media_id=name, title=name, published_at=published, archived_at=archived))
    async with sessions() as session:
        data = await collector.catalogue_data(session)
        from gramly_partners.circles_bot import visible
        visible_count = await session.scalar(select(func.count()).select_from(Clip).join(Author).where(*visible()))
        assert data["clips"] == {"total": 5, "active": visible_count, "inactive": 3,
                                 "draft": 1, "archived": 1, "hidden_author": 1}
        assert visible_count == 2
        assert data["authors"] == {"total": 2, "active": 1, "inactive": 1}
        assert data["categories"] == 3


async def test_current_reactions_include_old_ratings_and_replace_changes_without_mixing_realms(app):
    sessions = app.state.sessions
    clip, _, _, _ = await catalog(sessions)
    async with sessions() as session, session.begin():
        session.add_all([Customer(id=1, telegram_id=1, is_test=False), Customer(id=2, telegram_id=2, is_test=False),
                         Customer(id=3, telegram_id=3, is_test=True), Customer(id=4, telegram_id=4, is_test=False)])
        await session.flush()
        session.add_all([ClipAccess(customer_id=ident, clip_id=clip, reaction=reaction,
                                    accessed_at=utcnow() - timedelta(days=180))
                         for ident, reaction in ((1, 1), (2, -1), (3, 1), (4, 0))])
    async with sessions() as session, session.begin():
        real = await collector.reaction_data(session, False)
        assert (real["likes"], real["dislikes"], real["rated_clips"]) == (1, 1, 1)
        assert real["clips"][0] == {"id": clip, "title": "Clip", "author": "Author", "likes": 1, "dislikes": 1}
        assert (await collector.reaction_data(session, True))["likes"] == 1
        access = await session.get(ClipAccess, (1, clip))
        access.reaction = -1
    async with sessions() as session, session.begin():
        changed = await collector.reaction_data(session, False)
        assert (changed["likes"], changed["dislikes"]) == (0, 2)
        (await session.get(ClipAccess, (1, clip))).reaction = 0
    async with sessions() as session:
        removed = await collector.reaction_data(session, False)
        assert (removed["likes"], removed["dislikes"]) == (0, 1)
        assert await session.scalar(select(func.count()).select_from(AnalyticsEvent)) == 0


async def test_optional_catalogue_timeout_and_reaction_cap_preserve_other_fresh_reports(app, monkeypatch):
    settings = app.state.settings
    settings.circles_analytics_enabled = True
    from gramly_partners import worker
    async def healthy(*_):
        return False
    async def slow_catalogue(session):
        await session.execute(text("SELECT pg_sleep(0.7)"))
    async def capped(*_, **kwargs):
        raise ValueError("analytics_reaction_working_set_limit")
    monkeypatch.setattr(worker, "hello_busy", healthy)
    monkeypatch.setattr(collector, "catalogue_data", slow_catalogue)
    monkeypatch.setattr(collector, "reaction_data", capped)
    def response(request):
        query = request.url.params.get("query", "")
        return httpx.Response(200, json={"status": "success", "data": {"result":
            [{"value": [1, "2" if "kube_deployment_spec_replicas" in query else "0"]}]
            if "partners_hello_paused" in query or "kube_deployment_spec_replicas" in query else []}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        assert await collector.collect(app.state.sessions, client, settings)
    async with app.state.sessions() as session:
        for section in ("overview", "content"):
            result = await analytics.snapshot(session, section, 7, True)
            assert result["status"] == "ready" and result["data"]
            assert result["data"]["catalogue"] is result["data"]["reactions"] is None


async def test_quality_missing_series_and_per_type_sample_counts():
    def response(request):
        query = request.url.params["query"]
        assert 'path="warm"' in query and 'path="cold"' in query
        return httpx.Response(200, json={"status": "success", "data": {"result": [
            {"metric": {"analytics_metric": "video_p95"}, "value": [1, "NaN"]}]}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        result = await collector.quality_data(client, utcnow())
    assert result["values"]["video_p95"] is None and not result["sample_sufficient"]


async def test_partial_coverage_never_claims_a_complete_period(app):
    async with app.state.sessions() as session, session.begin():
        result = await collector.coverage(session, utcnow())
        assert result["state"] == "partial" and result["writers"] == 0 and result["holes"]


@pytest.mark.parametrize("future", [False, True])
async def test_coverage_pending_is_bounded_by_collection_source_clock(app, future):
    now = utcnow()
    boots = ["circles:writer:clock-a", "circles:writer:clock-b"]
    preserved = {"since": (now-timedelta(hours=3)).isoformat(), "until": (now-timedelta(hours=2)).isoformat()}
    async with app.state.sessions() as session, session.begin():
        for key in boots:
            await collector.save(session, key, {"started_at": (now-timedelta(days=1)).isoformat(), "dropped": 0}, now)
        await collector.save(session, "circles:analytics:coverage", {"boots": boots, "dropped": 0,
            "tracking_since": (now-timedelta(days=1)).isoformat(), "holes": [preserved]}, now-timedelta(minutes=15))
        session.add(AnalyticsEvent(id="clock-pending", customer_id=301, is_test=True, kind="active", data={},
            at=now+timedelta(seconds=5) if future else now-timedelta(seconds=5)))
    async with app.state.sessions() as session, session.begin():
        result = await collector.coverage(session, now, expected_writers=2)
        assert result["state"] == ("complete" if future else "partial")
        assert result["oldest_pending"] == (None if future else (now-timedelta(seconds=5)).isoformat())
        assert result["holes"][0] == preserved
        assert len(result["holes"]) == (1 if future else 2)


@pytest.mark.parametrize("replicas", [None, 0, 2])
async def test_collection_drains_batches_and_produces_only_sanitized_snapshots(app, monkeypatch, replicas):
    sessions, settings, keys = context(app)
    settings.circles_analytics_enabled = True
    await tap(sessions, settings, keys, 301)
    await analytics.flush(sessions)
    from gramly_partners import worker
    async def healthy(*_):
        return False
    monkeypatch.setattr(worker, "hello_busy", healthy)
    def response(request):
        if "partners_hello_paused" in request.url.params["query"]:
            return httpx.Response(200, json={"status": "success", "data": {"result": [{"value": [1,"0"]}]}})
        if "kube_deployment_spec_replicas" in request.url.params["query"]:
            return httpx.Response(200, json={"status":"success","data":{"result":[] if replicas is None else [{"value":[1,str(replicas)]}]}})
        return httpx.Response(200, json={"status": "success", "data": {"result": []}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        assert await collector.collect(sessions, client, settings)
    async with sessions() as session:
        result = await analytics.snapshot(session, "overview", 7, True)
        assert result["data"]["new"] == 1
        assert result["coverage"]["state"] == "partial"
        assert result["coverage"]["expected_writers"] == (replicas or None)
        assert "username" not in json.dumps(result) and "telegram_id" not in json.dumps(result)
        inactive = await analytics.snapshot(session, "overview", 7, False)
        assert inactive["status"] == "unknown" and inactive["data"] is None
        assert inactive["coverage"]["reason"] == "inactive_realm"
        assert not inactive["coverage"]["period_complete"] and not inactive["coverage"]["comparison_complete"]
        snapshots = [await analytics.snapshot(session, section, 7, True)
                     for section in ("overview", "activation", "content", "quality")]
        assert len({item["collected_at"] for item in snapshots}) == 1


@pytest.mark.parametrize("action", ["start", "video", "reaction", "random"])
async def test_same_action_load_with_analytics_on_and_off(app, action):
    sessions, settings, keys = context(app)
    settings.circles_direct_sales = True
    settings.circles_random_enabled = True
    clip, _, _, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    if action == "reaction":
        await tap(sessions, settings, keys, 301, f"clip:{clip}")
    if action == "random":
        async with sessions() as session, session.begin():
            (await session.scalar(select(Customer))).views = 1000
    route = {"start": None, "video": f"clip:{clip}", "reaction": f"like:{clip}", "random": "random"}[action]
    timings = {False: [], True: []}
    for i in range(1040):
        enabled = bool(i % 2)
        settings.circles_analytics_enabled = enabled
        started = perf_counter()
        await tap(sessions, settings, keys, 301, route)
        if i >= 40:
            timings[enabled].append((perf_counter() - started) * 1000)
    summary = {str(key): {"samples": len(values), "p50_ms": statistics.median(values),
                         "p95_ms": statistics.quantiles(values, n=100)[94]} for key, values in timings.items()}
    summary["p95_ratio"] = summary["True"]["p95_ms"] / summary["False"]["p95_ms"]
    summary["main_pool_size"] = sessions.kw["bind"].pool.size()
    summary["overflow"] = max(0, sessions.kw["bind"].pool.overflow())
    report = Path(__file__).resolve().parents[3] / f"output/circles-analytics-admin-20261120/load-{action}.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(summary, indent=2))
    assert summary["p95_ratio"] <= 1.10, summary
    await analytics.flush(sessions)
    async with sessions() as session, session.begin():
        assert await collector.roll_events(session, utcnow()) == 500
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(AnalyticsEvent).where(AnalyticsEvent.processed_at.is_(None))) == 0


async def test_storage_limit_drops_only_behavior_and_keeps_the_bot_balance(app, monkeypatch):
    sessions, settings, keys = context(app)
    settings.circles_analytics_enabled = True
    await tap(sessions, settings, keys, 301)
    previous = AsyncSession.scalar
    async def capacity(session, statement, *args, **kwargs):
        if "n_live_tup" in str(statement):
            return 1_000_000
        return await previous(session, statement, *args, **kwargs)
    monkeypatch.setattr(AsyncSession, "scalar", capacity)
    await analytics.flush(sessions)
    assert not analytics.queue and analytics.omitted == 2
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(AnalyticsEvent)) == 0
        assert await session.scalar(select(Customer.views)) == 0
        writer = await session.get(ReportSnapshot, "circles:writer:"+analytics.BOOT)
        assert writer.payload["storage_limited"] and writer.payload["dropped"] == 2


async def test_nested_savepoint_does_not_publish_an_uncommitted_action(app):
    sessions = app.state.sessions
    async with sessions() as session:
        await session.begin()
        session.info["circles_analytics_enabled"] = True
        analytics.stage(session, SimpleNamespace(id=7, is_test=False), "active")
        async with session.begin_nested():
            await session.execute(text("SELECT 1"))
        assert not analytics.queue
        await session.rollback()
    assert not analytics.queue


async def test_stale_callbacks_do_not_record_activity(app):
    sessions, settings, keys = context(app)
    settings.circles_analytics_enabled = True
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user.screen = {"message_id": 77,"version":"current","pending":{}}
    count = len(analytics.queue)
    await tap(sessions, settings, keys, 301, "shop:views:0~old", message_id=77)
    assert len(analytics.queue) == count


async def test_report_budget_never_returns_a_silently_truncated_result(app):
    async with app.state.sessions() as session:
        with pytest.raises(ValueError, match="working_set_limit"):
            await collector.report_rows(session, select(AnalyticsPerson), [50_001])


async def test_prepaid_access_and_repeated_days_have_one_unique_open_per_period(app):
    sessions, settings, keys = context(app)
    settings.circles_analytics_enabled = settings.circles_direct_sales = True
    clip, _, _, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user_id = user.id
        session.add(ClipAccess(customer_id=user.id, clip_id=clip))
    for _ in range(2):
        await tap(sessions, settings, keys, 301, f"clip:{clip}")
    await analytics.flush(sessions)
    async with sessions() as session, session.begin():
        await collector.roll_events(session, utcnow())
        session.add(AnalyticsEvent(id="earlier-day", at=utcnow()-timedelta(days=1), customer_id=user_id,
                                   is_test=True, kind="view", data={"clip_id":clip}))
    async with sessions() as session, session.begin():
        await collector.roll_events(session, utcnow())
    async with sessions() as session:
        data = await collector.product_data(session, 7, True, utcnow())
        assert data["content"]["clips"][0]["open"] == 1
        assert await session.scalar(select(func.count()).select_from(AnalyticsOpenDay)) == 2
        assert await session.scalar(select(Customer.trial_remaining)) == 2


async def test_first_report_with_dropped_events_is_never_complete(app):
    now = utcnow()
    async with app.state.sessions() as session, session.begin():
        for boot, dropped in (("a",3),("b",0)):
            session.add(ReportSnapshot(key="circles:writer:"+boot, parameters={}, collected_at=now,
                payload={"started_at":(now-timedelta(hours=1)).isoformat(),"dropped":dropped}))
    async with app.state.sessions() as session, session.begin():
        state = await collector.coverage(session, now)
        assert state["writers"] == 2 and state["state"] == "partial" and state["holes"]


async def test_calendar_period_and_prior_period_require_separate_coverage():
    now = datetime(2026, 11, 20, 1, 0, tzinfo=UTC)
    start = datetime(2026, 11, 14, 0, 0, tzinfo=collector.MOSCOW)
    state = {"state": "complete", "tracking_since": start.isoformat(), "holes": [], "boots": []}
    result = collector.period_coverage(state, now, 7)
    assert result["period_start_at"] == start.isoformat()
    assert result["period_complete"] and not result["comparison_complete"]
    state["tracking_since"] = (start - timedelta(days=7)).isoformat()
    assert collector.period_coverage(state, now, 7)["comparison_complete"]
    state["holes"] = [{"since": (start - timedelta(days=2)).isoformat(), "until": (start - timedelta(days=1)).isoformat()}]
    result = collector.period_coverage(state, now, 7)
    assert result["period_complete"] and not result["comparison_complete"]
    state["holes"] = [{"since": start.isoformat(), "until": start.isoformat()}]
    result = collector.period_coverage(state, now, 7)
    assert not result["period_complete"] and not result["comparison_complete"]


async def test_unique_open_survives_a_category_move_between_days(app):
    now = utcnow()
    async with app.state.sessions() as session, session.begin():
        for offset, category in ((0, "female"), (1, "alt")):
            session.add(AnalyticsOpenDay(day=now.astimezone(collector.MOSCOW).date()-timedelta(days=offset),
                customer_id=1, clip_id=7, is_test=True, author_id=3, category=category))
    async with app.state.sessions() as session:
        content = (await collector.product_data(session, 7, True, now))["content"]
        assert content["clips"] == [{"id": 7, "open": 1}]
        assert content["authors"] == [{"id": 3, "open": 1}]
        assert {r["id"]: r["open"] for r in content["categories"]} == {"female": 1, "alt": 1}


async def test_shared_report_inputs_preserve_period_boundaries_and_cohorts(app):
    sessions = app.state.sessions
    now = datetime(2026, 12, 4, 10, tzinfo=UTC)
    async with sessions() as session, session.begin():
        for ident, age in enumerate((1, 20, 60, 130), 1):
            joined = now - timedelta(days=age)
            session.add_all([AnalyticsEvent(id=f'new-{ident}', at=joined, customer_id=ident,
                is_test=True, kind='new', data={}), AnalyticsEvent(id=f'active-{ident}',
                at=joined+timedelta(hours=1), customer_id=ident, is_test=True, kind='active', data={})])
    async with sessions() as session, session.begin():
        await collector.roll_events(session, now)
    async with sessions() as session:
        prepared = await collector.product_inputs(session, 90, True, now)
        for days, new in ((7, 1), (30, 2), (90, 3)):
            expected = await collector.product_data(session, days, True, now)
            actual = await collector.product_data(session, days, True, now, prepared)
            assert actual == expected
            assert actual['overview']['new'] == new


async def test_promotion_snapshot_is_not_starved_by_engagement_backlog(app, monkeypatch):
    from gramly_partners import circles_engagement_analytics, worker
    from gramly_partners.circles_promotion_models import Promotion
    from gramly_partners.maintenance import ReportSnapshot

    settings = app.state.settings
    settings.circles_analytics_enabled = True
    clock = [0.0]
    monkeypatch.setattr(collector, 'monotonic', lambda: clock[0])

    async def healthy(*_):
        return False

    async def delayed_backlog(*_):
        clock[0] = 21.0
        return 0

    monkeypatch.setattr(worker, 'hello_busy', healthy)
    monkeypatch.setattr(circles_engagement_analytics, 'collect_pending', delayed_backlog)
    async with app.state.sessions() as session, session.begin():
        row = Promotion(interface_bot_id=settings.interface_bot_id, is_test=True, enabled=False,
            notices_enabled=False, title='Promotion', message='Message', template_ids=[])
        session.add(row)
        await session.flush()
        key = f'circles:promotion:{row.id}'

    def response(request):
        query = request.url.params.get('query', '')
        return httpx.Response(200, json={'status': 'success', 'data': {'result':
            [{'value': [1, '2' if 'kube_deployment_spec_replicas' in query else '0']}]
            if 'partners_hello_paused' in query or 'kube_deployment_spec_replicas' in query else []}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        assert await collector.collect(app.state.sessions, client, settings)
    async with app.state.sessions() as session:
        snapshot = await session.get(ReportSnapshot, key)
        assert snapshot is not None
        assert snapshot.payload['complete'] and snapshot.payload['source_at']


async def test_workspace_is_not_skipped_when_campaign_journal_uses_its_budget(app, monkeypatch):
    from gramly_partners import circles_engagement_analytics, circles_workspace, worker

    settings = app.state.settings
    settings.circles_analytics_enabled = True
    clock = [0.0]
    calls = []
    monkeypatch.setattr(collector, "monotonic", lambda: clock[0])

    async def healthy(*_):
        return False

    async def journal(*_):
        calls.append("journal")
        clock[0] = 21.0
        return 0

    async def workspace(*_):
        calls.append("workspace")

    monkeypatch.setattr(worker, "hello_busy", healthy)
    monkeypatch.setattr(circles_engagement_analytics, "collect_pending", journal)
    monkeypatch.setattr(circles_workspace, "collect_slices", workspace)

    def response(request):
        query = request.url.params.get("query", "")
        return httpx.Response(200, json={"status": "success", "data": {"result":
            [{"value": [1, "2" if "kube_deployment_spec_replicas" in query else "0"]}]
            if "partners_hello_paused" in query or "kube_deployment_spec_replicas" in query else []}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        assert await collector.collect(app.state.sessions, client, settings)
    assert calls[:2] == ["workspace", "journal"]


async def test_all_product_periods_publish_before_draining_campaign_backlog(app, monkeypatch):
    from gramly_partners import circles_engagement_analytics, worker

    settings = app.state.settings
    settings.circles_analytics_enabled = True
    clock, calls = [0.0], []
    monkeypatch.setattr(collector, 'monotonic', lambda: clock[0])
    original = collector.product_data

    async def healthy(*_):
        return False

    async def journal(*_):
        calls.append('journal')
        clock[0] = 1.0 if calls.count('journal') == 1 else 28.0
        return 500

    async def report(*args, **kwargs):
        calls.append('report')
        return await original(*args, **kwargs)

    monkeypatch.setattr(worker, 'hello_busy', healthy)
    monkeypatch.setattr(circles_engagement_analytics, 'collect_pending', journal)
    monkeypatch.setattr(collector, 'product_data', report)

    def response(request):
        query = request.url.params.get('query', '')
        return httpx.Response(200, json={'status': 'success', 'data': {'result':
            [{'value': [1, '2' if 'kube_deployment_spec_replicas' in query else '0']}]
            if 'partners_hello_paused' in query or 'kube_deployment_spec_replicas' in query else []}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        assert await collector.collect(app.state.sessions, client, settings)
    assert calls == ['journal', 'report', 'report', 'report', 'journal']
    async with app.state.sessions() as session:
        for days in (7, 30, 90):
            snapshot = await session.get(ReportSnapshot, f'circles:analytics:1:{days}:overview')
            assert snapshot is not None and snapshot.payload['status'] == 'ready'
