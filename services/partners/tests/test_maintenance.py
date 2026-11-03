"""Isolated correctness and bounded-work checks; these are not peak-load or SLO evidence."""
import asyncio
import os
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from time import monotonic
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_partners import admin_api, app_api, maintenance, services
from gramly_partners.auth import AdminIdentity, current_admin, current_owner
from gramly_partners.config import Settings
from gramly_partners.maintenance import ReportSnapshot
from gramly_partners.models import (
    Base,
    CatalogItem,
    InboxEvent,
    LedgerEntry,
    ManagedBot,
    Media,
    Outbox,
    Owner,
    Program,
    ProgramAssignment,
    Sale,
    WebSession,
)
from gramly_partners.payment_models import PaymentOrder, PaymentReceipt

NOW = datetime(2026, 11, 4, 12, tzinfo=UTC)


@pytest_asyncio.fixture
async def maintenance_db(monkeypatch):
    monkeypatch.setattr(maintenance, "utcnow", lambda: NOW)
    url = os.environ.get("PARTNERS_TEST_DATABASE_URL", "")
    if url.rsplit("/", 1)[-1].split("?")[0] != "gramly_partners_maintenance_test":
        pytest.skip("Destructive fixture requires gramly_partners_maintenance_test")
    engine = create_async_engine(url, pool_size=4, max_overflow=0)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add_all([Owner(id=1, telegram_id=101), Owner(id=2, telegram_id=202),
                         Program(id=1, slug="circles", name="Кружки")])
        await session.flush()
        session.add(ManagedBot(id=1, owner_id=1, telegram_id=1001, program_id=1, status="active"))
        session.add(Media(id="00000000-0000-0000-0000-000000000001", storage_key="synthetic/one",
                          size_bytes=4, uploaded_by="test"))
        await session.flush()
        session.add(ProgramAssignment(id=1, bot_id=1, program_id=1))
        session.add(CatalogItem(id=1, program_id=1, title="Bundle", price_cents=500,
                                media_id="00000000-0000-0000-0000-000000000001"))
    yield sessions
    await engine.dispose()


async def collect_value():
    return {"sales_usd": "123.45", "sales_count": 7}


async def seed_snapshot(sessions, key="one", *, parameters=None):
    async with sessions() as session, session.begin():
        session.add(ReportSnapshot(key=key, parameters=parameters or {}, payload=await collect_value(),
                                   collected_at=NOW - timedelta(minutes=10), retry_after=NOW - timedelta(minutes=1)))


@pytest.mark.asyncio
async def test_retention_is_bounded_and_preserves_financial_unfinished_and_ambiguous_rows(maintenance_db):
    sessions = maintenance_db
    old = NOW - timedelta(days=500)
    async with sessions() as session, session.begin():
        session.add_all(InboxEvent(source_key="client:1", update_id=i, payload_ciphertext="{}",
                                   status="done", created_at=old, finished_at=old) for i in range(1005))
        session.add_all(Outbox(chat_id=501, payload_ciphertext="{}", status="sent", created_at=old,
                              sent_at=old) for _ in range(1003))
        session.add_all(Outbox(chat_id=501, payload_ciphertext="{}", status="cancelled", created_at=old)
                        for _ in range(2))
        session.add_all(InboxEvent(source_key="client:1", update_id=2000+i, payload_ciphertext="{}",
                                   status=status, created_at=old, finished_at=old)
                        for i, status in enumerate(("pending", "processing", "dead", "unknown")))
        session.add_all(Outbox(chat_id=501, payload_ciphertext="{}", status=status, created_at=old, sent_at=old)
                        for status in ("pending", "processing", "dead", "unknown"))
        session.add(InboxEvent(source_key="client:1", update_id=3000, payload_ciphertext="{}", status="done",
                               created_at=old, finished_at=NOW - timedelta(days=180)))
        session.add(InboxEvent(source_key="client:1", update_id=3001, payload_ciphertext="{}", status="done",
                               created_at=old, finished_at=old, lease_token="active-lease"))
        session.add(InboxEvent(source_key="client:1", update_id=3002, payload_ciphertext="{}", status="done",
                               created_at=old))
        session.add(Outbox(chat_id=501, payload_ciphertext="{}", status="sent", created_at=old,
                           sent_at=NOW - timedelta(days=30)))
        session.add(Outbox(chat_id=501, payload_ciphertext="{}", status="sent", created_at=old))
        session.add(Outbox(chat_id=501, payload_ciphertext="{}", status="cancelled", created_at=old,
                           lease_token="active-lease"))
        sale = Sale(owner_id=1, bot_id=1, program_id=1, program_name="Кружки", owner_share_bps=7500,
                    buyer_telegram_id=501, provider_reference="synthetic", gross_cents=500, fee_cents=0,
                    owner_cents=375, platform_cents=125, created_at=old)
        session.add(sale)
        await session.flush()
        session.add(LedgerEntry(owner_id=1, sale_id=sale.id, kind="commission", amount_cents=375, created_at=old))
        order = PaymentOrder(id="00000000-0000-0000-0000-000000000001", owner_id=1, bot_id=1, instance_id=1,
                             program_id=1, program_name="Кружки", bundle_id=1, publication_version=1,
                             bundle_title="Bundle", buyer_telegram_id=501, provider="crypto_pay", is_test=True,
                             price_cents=500, owner_share_bps=7500, original_currency="USD",
                             expected_amount=Decimal("5.00"), valuation_kind="test", expires_at=NOW, created_at=old)
        session.add(order)
        await session.flush()
        session.add(PaymentReceipt(order_id=order.id, provider="crypto_pay", reference="synthetic",
                                   is_test=True, original_currency="USD", original_amount="5.00",
                                   payload_ciphertext="{}", created_at=old))
    with patch.object(maintenance, "utcnow", return_value=NOW):
        assert await maintenance.cleanup_tick(sessions, "inbox") == 1000
        assert await maintenance.cleanup_tick(sessions, "outbox") == 1000
        assert await maintenance.cleanup_tick(sessions, "inbox") == 5
        assert await maintenance.cleanup_tick(sessions, "outbox") == 5
        assert await maintenance.cleanup_tick(sessions, "inbox") == 0
        assert await maintenance.cleanup_tick(sessions, "outbox") == 0
    async with sessions() as session:
        assert await session.scalar(select(func.count(InboxEvent.id))) == 7
        assert await session.scalar(select(func.count(Outbox.id))) == 7
        for model in (Sale, LedgerEntry, PaymentOrder, PaymentReceipt):
            assert await session.scalar(select(func.count()).select_from(model)) == 1


@pytest.mark.asyncio
async def test_cleanup_skips_locked_rows_and_commits_each_batch(maintenance_db):
    sessions = maintenance_db
    old = NOW - timedelta(days=181)
    async with sessions() as session, session.begin():
        session.add_all(InboxEvent(source_key="owner", update_id=i, payload_ciphertext="{}", status="done",
                                   finished_at=old) for i in range(2))
    async with sessions() as held, held.begin():
        await held.scalar(select(InboxEvent).where(InboxEvent.id == 1).with_for_update())
        with patch.object(maintenance, "utcnow", return_value=NOW):
            assert await maintenance.cleanup_tick(sessions, "inbox") == 1
        async with sessions() as observer:
            assert await observer.get(InboxEvent, 2) is None
            assert await observer.get(InboxEvent, 1) is not None
    with patch.object(maintenance, "utcnow", return_value=NOW):
        assert await maintenance.cleanup_tick(sessions, "inbox") == 1


@pytest.mark.asyncio
async def test_expired_sessions_cleanup_is_bounded_and_preserves_current_sessions(maintenance_db):
    sessions = maintenance_db
    async with sessions() as session, session.begin():
        session.add_all(WebSession(token_hash=f"{number:064x}", owner_id=1, csrf_hash="synthetic",
                                   expires_at=NOW - timedelta(days=2)) for number in range(1003))
        for number, expiry in enumerate((NOW + timedelta(hours=1), NOW - timedelta(hours=12),
                                        NOW - timedelta(days=1)), start=2000):
            session.add(WebSession(token_hash=f"{number:064x}", owner_id=1, csrf_hash="synthetic", expires_at=expiry))
    assert await maintenance.cleanup_tick(sessions, "sessions") == 1000
    assert await maintenance.cleanup_tick(sessions, "sessions") == 3
    assert await maintenance.cleanup_tick(sessions, "sessions") == 0
    async with sessions() as session:
        assert await session.scalar(select(func.count(WebSession.token_hash))) == 3


@pytest.mark.asyncio
async def test_global_refresh_slot_rejects_cross_key_stampede_without_waiting(maintenance_db):
    sessions = maintenance_db
    await seed_snapshot(sessions, "stale")
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def slow():
        calls.append("slow")
        entered.set()
        await release.wait()
        return await collect_value()

    async def first():
        async with sessions() as session, session.begin():
            return await maintenance.cached_report(session, "first", {}, slow)

    task = asyncio.create_task(first())
    await entered.wait()
    try:
        started = monotonic()
        async with sessions() as session, session.begin():
            stale = await maintenance.cached_report(session, "stale", {}, collect_value)
            assert stale["stale"] and stale["sales_usd"] == "123.45"
            with pytest.raises(HTTPException) as unavailable:
                await maintenance.cached_report(session, "cold", {}, collect_value)
            assert unavailable.value.status_code == 503
            assert unavailable.value.headers["Retry-After"] == "2"
        assert monotonic() - started < 1
        assert calls == ["slow"]
    finally:
        release.set()
        await task
    async with sessions() as session, session.begin():
        assert not (await maintenance.cached_report(session, "cold", {}, collect_value))["stale"]


@pytest.mark.asyncio
async def test_refresh_error_preserves_values_timestamp_backoff_and_parameter_isolation(maintenance_db):
    sessions = maintenance_db
    await seed_snapshot(sessions, parameters={"period": "old"})
    calls = []

    async def broken(session):
        calls.append(1)
        await session.execute(text("SELECT 1 / 0"))
        return {}

    with patch.object(maintenance, "utcnow", return_value=NOW):
        async with sessions() as session, session.begin():
            result = await maintenance.cached_report(session, "one", {"period": "old"}, lambda: broken(session))
            assert result["stale"] and result["sales_usd"] == "123.45"
            assert result["collected_at"] == (NOW - timedelta(minutes=10)).isoformat()
        async with sessions() as session, session.begin():
            assert (await maintenance.cached_report(session, "one", {"period": "old"}, lambda: broken(session)))["stale"]
            with pytest.raises(HTTPException):
                await maintenance.cached_report(session, "one", {"period": "different"}, collect_value)
    assert calls == [1]
    async with sessions() as session:
        row = await session.get(ReportSnapshot, "one")
        assert row.parameters == {"period": "old"} and row.payload["sales_usd"] == "123.45"
        assert row.retry_after == NOW + timedelta(seconds=30)


@pytest.mark.asyncio
async def test_parameter_changes_replace_single_bounded_key_immediately(maintenance_db):
    sessions = maintenance_db
    with patch.object(maintenance, "utcnow", return_value=NOW):
        for period in ("first", "second"):
            async with sessions() as session, session.begin():
                result = await maintenance.cached_report(session, "owner:1:test", {"period": period}, collect_value)
                assert not result["stale"]
    async with sessions() as session:
        assert await session.scalar(select(func.count(ReportSnapshot.key))) == 1
        assert (await session.get(ReportSnapshot, "owner:1:test")).parameters == {"period": "second"}


@pytest.mark.asyncio
@pytest.mark.parametrize("active_sql", [False, True])
async def test_external_cancellation_rolls_back_and_releases_refresh_slot(maintenance_db, active_sql):
    sessions = maintenance_db
    entered = asyncio.Event()

    async def cancelled():
        async with sessions() as session, session.begin():
            async def blocked():
                entered.set()
                if active_sql:
                    await session.execute(text("SELECT pg_sleep(3)"))
                else:
                    await asyncio.Event().wait()
            await maintenance.cached_report(session, "cancelled", {}, blocked)

    task = asyncio.create_task(cancelled())
    await entered.wait()
    if active_sql:
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with sessions() as session, session.begin():
        assert await session.get(ReportSnapshot, "cancelled") is None
        assert not (await maintenance.cached_report(session, "after-cancel", {}, collect_value))["stale"]


@pytest.mark.asyncio
async def test_sql_and_total_refresh_deadlines_preserve_stale_cache(maintenance_db):
    sessions = maintenance_db
    await seed_snapshot(sessions, "sql-timeout")
    await seed_snapshot(sessions, "total-timeout")
    for key in ("sql-timeout", "total-timeout"):
        async with sessions() as session, session.begin():
            async def slow(key=key):
                if key == "sql-timeout":
                    await session.execute(text("SELECT pg_sleep(3)"))
                else:
                    await session.execute(text("SELECT pg_sleep(1.1)"))
                    await session.execute(text("SELECT pg_sleep(1.1)"))
                return {}
            started = monotonic()
            result = await maintenance.cached_report(session, key, {}, slow)
            assert monotonic() - started < 3
            assert result["stale"] and result["sales_usd"] == "123.45"
            assert await session.scalar(text("SELECT 1")) == 1


@pytest.mark.asyncio
async def test_terminal_diagnostics_cache_avoids_recount_for_300_seconds(maintenance_db):
    sessions = maintenance_db
    async with sessions() as session, session.begin():
        session.add(InboxEvent(source_key="owner", update_id=1, payload_ciphertext="{}", status="dead"))
        session.add(Outbox(chat_id=501, payload_ciphertext="{}", status="unknown"))
    queries = []

    def query_seen(_conn, _cursor, statement, _params, _context, _many):
        if "GROUP BY" in statement and "partners_inbox_event" in statement:
            queries.append(statement)

    engine = sessions.kw["bind"]
    event.listen(engine.sync_engine, "before_cursor_execute", query_seen)
    try:
        for seconds in (0, 10, 299, 301):
            with patch.object(maintenance, "utcnow", return_value=NOW + timedelta(seconds=seconds)):
                async with sessions() as session, session.begin():
                    result = await maintenance.terminal_metrics(session)
                    assert result["inbox"] == {"dead": 1, "unknown": 0}
                    assert result["outbox"] == {"dead": 0, "unknown": 1}
        assert len(queries) == 2
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", query_seen)


@pytest_asyncio.fixture
async def stats_client(maintenance_db):
    app = FastAPI()
    app.state.sessions, app.state.settings = maintenance_db, Settings()
    app.include_router(app_api.router)
    app.include_router(admin_api.router)

    async def owner():
        return Owner(id=1, telegram_id=101)

    async def admin():
        return AdminIdentity("synthetic", permissions=frozenset({"analytics.view"}))

    app.dependency_overrides[current_owner] = owner
    app.dependency_overrides[current_admin] = admin
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.test") as client:
        yield client


@pytest.mark.asyncio
async def test_dashboard_cache_keeps_exact_aggregates_and_fresh_balance(maintenance_db, stats_client, monkeypatch):
    async with maintenance_db() as session, session.begin():
        await services.create_mock_sale(session, bot_id=1, buyer_telegram_id=501, buyer_username="synthetic",
                                        gross_usd="100.00", gateway_fee_usd="4.00", started_at=NOW, paid_at=NOW)
    path = "/api/v1/dashboard?date_from=2026-11-01&date_to=2026-11-30&group=month"
    result = (await stats_client.get(path)).json()
    assert result["totals"]["owner_income_usd"] == "72.00"
    assert result["totals"]["conversion_percent"] == "100.00"
    assert result["series"][0]["owner_income_usd"] == "72.00"
    assert result["balance"]["available_usd"] == "72.00" and not result["stale"]
    async with maintenance_db() as session, session.begin():
        session.add(LedgerEntry(owner_id=1, kind="commission", amount_cents=17))

    async def should_not_collect(*_args):
        raise AssertionError("Cache hit reran analytics")

    monkeypatch.setattr(services, "totals", should_not_collect)
    result = (await stats_client.get(path)).json()
    assert result["balance"]["available_usd"] == "72.17"
    assert result["totals"]["owner_income_usd"] == "72.00"
    async with maintenance_db() as session:
        snapshot = await session.get(ReportSnapshot, "dashboard:1:True")
        assert snapshot is not None and "balance" not in snapshot.payload
    monkeypatch.undo()
    async with maintenance_db() as session, session.begin():
        other = await services.dashboard(session, 2, None, date(2026, 11, 1), date(2026, 11, 30), "month")
        live = await services.dashboard(session, 1, None, date(2026, 11, 1), date(2026, 11, 30), "month", False)
        assert other["totals"]["sales_count"] == live["totals"]["sales_count"] == 0


@pytest.mark.asyncio
async def test_invalid_dashboard_period_rejected_before_analytics(maintenance_db, monkeypatch):
    async def forbidden(*_args):
        raise AssertionError("Invalid report executed analytics")

    monkeypatch.setattr(services, "totals", forbidden)
    async with maintenance_db() as session:
        with pytest.raises(HTTPException) as error:
            await services.dashboard(session, 1, None, date(2025, 1, 1), date(2026, 1, 1), "day")
        assert error.value.status_code == 422
        assert await session.scalar(select(func.count(ReportSnapshot.key))) == 0


@pytest.mark.asyncio
async def test_route_commits_summary_and_cold_error_backoff(maintenance_db, stats_client, monkeypatch):
    response = await stats_client.get("/api/admin/v1/partners/summary")
    assert response.status_code == 200 and not response.json()["stale"]
    async with maintenance_db() as session:
        assert await session.get(ReportSnapshot, "summary:True") is not None

    async def broken(*_args):
        raise TimeoutError

    monkeypatch.setattr(services, "totals", broken)
    response = await stats_client.get("/api/v1/dashboard")
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "2"
    async with maintenance_db() as session:
        row = await session.get(ReportSnapshot, "dashboard:1:True")
        assert row is not None and row.payload is None and row.retry_after > datetime.now(UTC)
