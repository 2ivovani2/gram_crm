from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event
from test_team import admin_headers

from gramly_partners.models import ManagedBot, Owner, PayoutRequest, ProgramAssignment, Sale
from gramly_partners.services import bots_json

pytestmark = pytest.mark.asyncio


async def test_owner_search_filters_all_pages_and_escapes_wildcards(app, client):
    async with app.state.sessions() as session, session.begin():
        session.add_all(Owner(id=i, telegram_id=1000+i, first_name=f"Владелец {i}") for i in range(3, 34))
        session.add(Owner(id=34, telegram_id=1034, username="Нужный_100%"))
    page = (await client.get("/api/admin/v1/partners/owners?page=2", headers=admin_headers())).json()
    assert page["total"] == 34 and len(page["items"]) == 9
    for query in ("@нужный", "%", "1034"):
        result = await client.get("/api/admin/v1/partners/owners", params={"q": query}, headers=admin_headers())
        assert result.status_code == 200, result.text
        assert result.json()["total"] == 1 and result.json()["items"][0]["id"] == 34


async def test_moscow_dates_are_inclusive_with_same_count_and_rows(app, client):
    start = datetime(2026, 11, 2, 21, tzinfo=UTC)
    async with app.state.sessions() as session, session.begin():
        session.add_all(Owner(id=i+3, telegram_id=1000+i, created_at=stamp) for i, stamp in enumerate([
            start-timedelta(microseconds=1), start, start+timedelta(days=1,microseconds=-1), start+timedelta(days=1)]))
    result = await client.get("/api/admin/v1/partners/owners", params={
        "date_from": "2026-11-03", "date_to": "2026-11-03", "q": "100"}, headers=admin_headers())
    assert result.status_code == 200, result.text
    assert result.json()["total"] == 2 and [r["id"] for r in result.json()["items"]] == [4, 5]
    for params in ({"date_from":"2026-11-04","date_to":"2026-11-03"}, {"q":"x"*129}, {"date_to":"9999-12-31"}):
        assert (await client.get("/api/admin/v1/partners/owners", params=params, headers=admin_headers())).status_code == 422


async def test_bot_status_and_financial_filters_preserve_test_live(app, client):
    async with app.state.sessions() as session, session.begin():
        bot = ManagedBot(id=1, owner_id=1, telegram_id=700, program_id=1, title="Нужный бот", status="paused")
        session.add(bot)
        await session.flush()
        for i, mode in ((1, True), (2, False)):
            session.add(Sale(id=i, provider_reference=f"isolated-{i}", bot_id=1, owner_id=1, program_id=1,
                program_name="Кружки", owner_share_bps=5000, buyer_telegram_id=900+i, buyer_username="Buyer",
                gross_cents=100, fee_cents=0, owner_cents=50, platform_cents=50, is_test=mode))
            session.add(PayoutRequest(id=i, owner_id=1, amount_cents=1000, is_test=mode, status="unknown"))
    bots = await client.get("/api/admin/v1/partners/bots?q=нужный&status=paused", headers=admin_headers())
    assert bots.status_code == 200 and bots.json()["total"] == 1
    assert (await client.get("/api/admin/v1/partners/bots?status=active", headers=admin_headers())).json()["total"] == 0
    for mode, expected_id in (("test", 1), ("live", 2)):
        sales = (await client.get(f"/api/admin/v1/partners/sales?mode={mode}&q=нужный&status=confirmed", headers=admin_headers())).json()
        payouts = (await client.get(f"/api/admin/v1/partners/payouts?mode={mode}&status=unknown&q=1", headers=admin_headers())).json()
        assert sales["total"] == payouts["total"] == 1
        assert sales["items"][0]["id"] == payouts["items"][0]["id"] == expected_id
        assert sales["items"][0]["gross_usd"] == "1.00"
        assert payouts["items"][0]["is_test"] is (mode == "test")


async def test_bulk_bot_summary_has_constant_query_count(app):
    async with app.state.sessions() as session, session.begin():
        rows = [ManagedBot(id=i, owner_id=1, telegram_id=700+i, program_id=1, status="active") for i in range(1,26)]
        session.add_all(rows)
        await session.flush()
        session.add_all(ProgramAssignment(bot_id=row.id, program_id=1) for row in rows)
        await session.flush()
        statements = []
        engine = session.bind.sync_engine
        def capture(_conn, _cursor, sql, _params, _context, _many):
            statements.append(sql)
        event.listen(engine, "before_cursor_execute", capture)
        try:
            result = await bots_json(session, rows)
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        assert len(statements) == 4
        assert len(result) == 25 and all(r["program_name"] == "Кружки" and r["instance_id"] and
            r["assigned_bundles"] == r["pending_bundles"] == 0 and r["next_cycle_at"] for r in result)


async def test_catalog_page_batches_media_without_reordering_or_dropping_legacy(app, client):
    from uuid import uuid4

    from gramly_partners.content_models import BundleMedia
    from gramly_partners.models import CatalogItem, Media
    media_ids = [str(uuid4()), str(uuid4())]
    async with app.state.sessions() as session, session.begin():
        session.add_all(Media(id=identifier, storage_key=f"test/{identifier}", size_bytes=10, uploaded_by="test") for identifier in media_ids)
        await session.flush()
        session.add_all(CatalogItem(id=i, program_id=1, title=f"Bundle {i}", media_id=media_ids[0]) for i in range(1,26))
        await session.flush()
        session.add_all([BundleMedia(catalog_item_id=1, media_id=media_ids[1], position=0),
                         BundleMedia(catalog_item_id=1, media_id=media_ids[0], position=1)])
    async with app.state.sessions() as session:
        engine = session.bind.sync_engine
    statements=[]
    def capture(_conn, _cursor, sql, _params, _context, _many):
        statements.append(sql)
    event.listen(engine, "before_cursor_execute", capture)
    try:
        response=await client.get("/api/admin/v1/partners/catalog", headers=admin_headers())
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert response.status_code==200,response.text
    assert len(statements)==3
    assert response.json()["items"][0]["media_ids"]==[media_ids[1],media_ids[0]]
    assert response.json()["items"][1]["media_ids"]==[media_ids[0]]
