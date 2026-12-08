from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from test_circles import catalog, context
from test_team import admin_headers

from gramly_partners.auth import resource_permission
from gramly_partners.circles_admin import router
from gramly_partners.circles_analytics_collect import financial_fact, roll_finance, save
from gramly_partners.circles_analytics_models import AnalyticsDirty, AnalyticsSlice
from gramly_partners.circles_models import Customer, CustomerBotState, Order
from gramly_partners.circles_referral_models import ReferralParticipant
from gramly_partners.circles_workspace import CUTOVER, bounds, collect_slices, read
from gramly_partners.models import utcnow

pytestmark = pytest.mark.asyncio
PREFIX = '/api/admin/v1/partners/circles'


@pytest.mark.parametrize('path', ['/analytics/workspace', '/referrals/1/report', '/purchases/order-id'])
async def test_real_reader_permissions(path):
    assert resource_permission('/circles'+path, 'GET') == 'analytics.view'


async def test_periods_are_moscow_and_custom_limits_are_enforced():
    now = datetime(2026, 11, 30, 22, 0, tzinfo=UTC)
    assert str(bounds('today', now=now)[0]) == '2026-12-01'
    assert str(bounds('yesterday', now=now)[0]) == '2026-11-30'
    assert bounds('since', now=now)[0] == CUTOVER.astimezone(ZoneInfo('Europe/Moscow')).date()
    with pytest.raises(HTTPException):
        bounds('custom', now.date()-timedelta(days=90), now.date(), now)
    with pytest.raises(HTTPException):
        bounds('custom', now.date(), now.date()+timedelta(days=2), now)


async def seed(app):
    sessions, settings, _ = context(app)
    _, _, pack, _ = await catalog(sessions)
    now = utcnow()
    joined = max(CUTOVER+timedelta(days=1), now-timedelta(days=2))
    async with sessions() as session, session.begin():
        inviter = Customer(telegram_id=555, is_test=True, username='referrer', name='Referrer')
        zero = Customer(telegram_id=556, is_test=True, username='zero', name='Zero')
        session.add_all([inviter, zero])
        await session.flush()
        buyer = Customer(telegram_id=557, is_test=True, name='Buyer', inviter_id=inviter.id)
        second = Customer(telegram_id=558, is_test=True, name='Unpaid', inviter_id=inviter.id)
        session.add_all([buyer, second])
        await session.flush()
        session.add_all([CustomerBotState(customer_id=u.id, interface_bot_id=settings.interface_bot_id,
            started_at=joined, snapshot={}) for u in (inviter, buyer, second, zero)])
        session.add_all([ReferralParticipant(customer_id=u.id, inviter_id=inviter.id,is_test=True,joined_at=joined) for u in (buyer,second)])
        for ident, bot, state in [('new-order',settings.interface_bot_id,'paid'),('old-order',999,'paid'),('waiting',settings.interface_bot_id,'pending')]:
            session.add(Order(id=ident, customer_id=buyer.id, interface_bot_id=bot, is_test=True,
                kind='views',units=10,pack_id=pack,provider='crypto_pay',price_cents=750,status=state,
                provider_invoice_id=ident,paid_at=joined+timedelta(hours=1) if state=='paid' else None,
                created_at=joined+timedelta(minutes=30),expires_at=now+timedelta(hours=1)))
        await session.flush()
        for ident in ('new-order','old-order','waiting'):
            await financial_fact(session,'order',ident)
        await roll_finance(session,now)
        await save(session,'circles:finance:backfill',{'orders_done':True,'grants_done':True},now)
    for _ in range(3):
        async with sessions() as session, session.begin():
            await collect_slices(session,settings,True,now)
    return inviter.id,buyer.id,second.id


async def test_prepared_unique_referral_ranking_and_finance_match(app,client):
    app.include_router(router)
    inviter,buyer,_ = await seed(app)
    response = await client.get(PREFIX+'/referrals?ranking=true&is_test=true',headers=admin_headers())
    assert response.status_code == 200,response.text
    data=response.json()
    assert data['total']==1 and data['items'][0]['id']==inviter
    row=data['items'][0]
    assert (row['starts'],row['payers'],row['orders'],row['usd_cents'])==(2,1,1,750)
    assert row['conversion']['denominator']==0 and row['conversion']['percent'] is None
    assert row['immature']==2
    # Starts are visible even without a referral wallet or valuation record.
    assert row['username']=='referrer'
    report=await client.get(PREFIX+'/analytics/workspace?is_test=true&basis=paid',headers=admin_headers())
    assert report.status_code==200,report.text
    body=report.json()
    assert body['overview']['started']==4
    assert body['payments']['summary']['usd_cents']==750
    assert body['payments']['payers']==1
    assert body['coverage']['behavior'] is False
    detail=await client.get(PREFIX+f'/referrals/{inviter}/report?is_test=true',headers=admin_headers())
    assert detail.status_code==200 and len(detail.json()['items'])==2
    # Read-only endpoint cannot create dirty work or launch the collector.
    async with app.state.sessions() as session:
        count=len(list(await session.scalars(select(AnalyticsDirty))))
    await client.get(PREFIX+'/analytics/workspace?is_test=true',headers=admin_headers())
    async with app.state.sessions() as session:
        assert len(list(await session.scalars(select(AnalyticsDirty))))==count
    wrong=await client.get(PREFIX+f'/referrals/{inviter}/report?is_test=false',headers=admin_headers())
    assert wrong.status_code==404


async def test_live_payment_filters_archive_and_separate_current_bot(app,client):
    app.include_router(router)
    inviter,buyer,_ = await seed(app)
    headers=admin_headers()
    result=await client.get(PREFIX+f'/purchases?workspace=true&is_test=true&inviter={inviter}',headers=headers)
    assert result.status_code==200,result.text
    assert {r['id'] for r in result.json()['items']}=={'new-order','waiting'}
    paid=await client.get(PREFIX+'/purchases?workspace=true&is_test=true&status=paid',headers=headers)
    assert [r['id'] for r in paid.json()['items']]==['new-order']
    archive=await client.get(PREFIX+'/purchases?workspace=true&is_test=true&scope=all',headers=headers)
    assert len(archive.json()['items'])==3
    report=await client.get(PREFIX+'/analytics/workspace?is_test=true&provider=crypto_pay&status=pending',headers=headers)
    assert report.json()['payments']['summary']['pending']==1
    assert report.json()['payments']['summary']['usd_cents']==0
    detail=await client.get(PREFIX+'/purchases/new-order?is_test=true',headers=headers)
    assert detail.status_code==200 and detail.json()['events']==[]
    assert (await client.get(PREFIX+'/purchases/new-order?is_test=false',headers=headers)).status_code==404
    users=await client.get(PREFIX+f'/customers?workspace=true&is_test=true&q={buyer}&purchases=yes',headers=headers)
    assert users.status_code==200,users.text
    assert [u['id'] for u in users.json()['items']]==[buyer]
    assert (await client.get(PREFIX+'/analytics/workspace?is_test=true&provider=unsafe',headers=headers)).status_code==422


async def test_refund_and_repeated_collection_do_not_double_count(app):
    await seed(app)
    sessions,settings,_=context(app)
    async with sessions() as session, session.begin():
        order=await session.get(Order,'new-order')
        order.status='refunded'
        await session.flush()
        await financial_fact(session,'order',order.id)
        await financial_fact(session,'order',order.id)
        await roll_finance(session,utcnow())
    async with sessions() as session,session.begin():
        await collect_slices(session,settings,True,utcnow())
    async with sessions() as session:
        value=await read(session,settings,True,basis='paid')
        assert value['payments']['summary']['usd_cents']==0
        assert value['payments']['summary']['refunded']==1
        assert value['payments']['payers']==1
        assert value['coverage']['financial'] is True
        assert await session.scalar(select(AnalyticsSlice).limit(1)) is not None


async def test_ordered_funnel_does_not_hide_purchase_on_another_path():
    from types import SimpleNamespace

    from gramly_partners.circles_workspace import cohort
    start=datetime(2026,11,26,22,30,tzinfo=UTC)
    began=SimpleNamespace(customer_id=1,started_at=start)
    order=SimpleNamespace(id='paid',paid_at=start+timedelta(hours=1),created_at=start+timedelta(minutes=20),
        payment_status='paid',status='paid',invoice_created=True,currency='USD',usd_cents=750,rub_cents=0,stars=0)
    result=cohort(began,{},[order],{datetime(2026,11,28).date()},start+timedelta(days=8))
    assert result['24']['paid'] is True
    assert result['24']['stages']==[True,False,False,False,False]
    assert result['d1'] is True and result['d7'] is False and result['d30'] is None


async def test_partial_refund_keeps_the_remaining_nominal_without_float():
    from types import SimpleNamespace

    from gramly_partners.circles_workspace import amounts
    order=SimpleNamespace(id='one',payment_status='refunded',status='refunded',currency='RUB',rub_cents=1999,usd_cents=0,stars=0)
    assert amounts([order],{'one':500})=={'rub_cents':1499,'usd_cents':0,'stars':0}
    assert amounts([order])=={'rub_cents':0,'usd_cents':0,'stars':0}


async def test_new_activity_does_not_invalidate_an_already_published_snapshot(app):
    await seed(app)
    sessions,settings,_=context(app)
    from gramly_partners.circles_analytics_models import AnalyticsFinanceChange
    async with sessions() as session:
        before=await read(session,settings,True,basis="paid")
        assert before["coverage"]["financial"] is True
    async with sessions() as session,session.begin():
        session.add(AnalyticsFinanceChange(kind="order",source="later-order",at=utcnow()+timedelta(seconds=1)))
    async with sessions() as session:
        after=await read(session,settings,True,basis="paid")
        assert after["coverage"]["financial"] is True
        assert after["payments"] == before["payments"]


@pytest.mark.parametrize("inside", [False, True])
async def test_selected_prepared_period_is_independent_of_global_dirty_work(app, inside):
    from sqlalchemy import delete

    from gramly_partners.circles_workspace import MOSCOW

    _, buyer, _ = await seed(app)
    sessions, settings, _ = context(app)
    now = utcnow()
    original_source = now - timedelta(hours=2)
    async with sessions() as session, session.begin():
        state = await session.get(CustomerBotState, (buyer, settings.interface_bot_id))
        day = state.started_at.astimezone(MOSCOW).date()
        snapshot = await session.get(AnalyticsSlice, (settings.interface_bot_id, True, day))
        snapshot.source_at = original_source
        await session.execute(delete(AnalyticsDirty))
        session.add(AnalyticsDirty(is_test=True, day=day if inside else day + timedelta(days=1)))
        await save(session, f"circles:workspace:{settings.interface_bot_id}:1",
                   {"backfill_complete": False, "financial_complete": True, "referrals_complete": True}, now)
        hole = {"since": (now-timedelta(hours=3)).isoformat(), "until": (now-timedelta(hours=1)).isoformat()}
        await save(session, "circles:analytics:coverage", {"state": "partial", "holes": [hole],
                   "tracking_since": CUTOVER.isoformat()}, now)
    async with sessions() as session:
        result = await read(session, settings, True, "custom", day, day, basis="paid")
        assert result["overview"]["started"] == 4
        assert result["coverage"]["prepared"] is True
        assert result["coverage"]["backfill_complete"] is False
        assert result["coverage"]["financial"] is (not inside)
        assert result["coverage"]["referrals"] is (not inside)
        assert result["coverage"]["pending_days"] == ([str(day)] if inside else [])
        assert result["coverage"]["pending_old"] is inside
        assert result["coverage"]["available_days"] == result["coverage"]["expected_days"] == 1
        assert result["coverage"]["behavior"] is False and result["coverage"]["holes"] == 1
        assert result["source_at"] == original_source.isoformat()
        assert result["collected_at"] == now.isoformat() and result["stale"] is False


async def test_missing_selected_slice_is_still_unknown_even_with_completed_backfill(app):
    from sqlalchemy import delete

    from gramly_partners.circles_workspace import MOSCOW

    await seed(app)
    sessions, settings, _ = context(app)
    day = utcnow().astimezone(MOSCOW).date()
    async with sessions() as session, session.begin():
        await session.execute(delete(AnalyticsSlice).where(AnalyticsSlice.interface_bot_id == settings.interface_bot_id,
            AnalyticsSlice.is_test.is_(True), AnalyticsSlice.day == day))
    async with sessions() as session:
        result = await read(session, settings, True, "today")
        assert result["coverage"]["prepared"] is False
        assert result["coverage"]["financial"] is False
        assert result["coverage"]["available_days"] == 0 and result["coverage"]["expected_days"] == 1
        assert result["source_at"] is None


async def test_equal_payment_timestamps_have_only_one_first_purchase(app):
    await seed(app)
    sessions,settings,_=context(app)
    async with sessions() as session,session.begin():
        first=await session.get(Order,'new-order')
        duplicate=Order(id='same-timestamp',customer_id=first.customer_id,interface_bot_id=first.interface_bot_id,
            is_test=True,kind='views',units=first.units,pack_id=first.pack_id,provider='crypto_pay',price_cents=750,
            status='paid',provider_invoice_id='same-timestamp',paid_at=first.paid_at,
            created_at=first.created_at,expires_at=first.expires_at)
        session.add(duplicate)
        await session.flush()
        await roll_finance(session,utcnow())
        await collect_slices(session,settings,True,utcnow())
    async with sessions() as session:
        data=await read(session,settings,True,basis='paid')
        assert data['payments']['summary']['first']==1
        assert data['payments']['summary']['repeat']==1
        assert data['payments']['summary']['usd_cents']==1500


async def test_missing_payment_time_is_unknown_and_never_silently_zero(app):
    await seed(app)
    sessions,settings,_=context(app)
    async with sessions() as session,session.begin():
        order=await session.get(Order,'new-order')
        order.paid_at=None
        await session.flush()
        await roll_finance(session,utcnow())
        await collect_slices(session,settings,True,utcnow())
    async with sessions() as session:
        data=await read(session,settings,True,basis='paid')
        assert data['coverage']['financial'] is False


async def test_archived_payments_keep_their_original_dates_and_filters(app,client):
    app.include_router(router)
    await seed(app)
    async with app.state.sessions() as session,session.begin():
        old=await session.get(Order,'old-order')
        old.created_at=CUTOVER-timedelta(days=2)
        old.paid_at=CUTOVER-timedelta(days=2)
    result=await client.get(PREFIX+'/purchases?workspace=true&is_test=true&scope=all&period=custom&since=2026-11-23&until=2026-11-23',headers=admin_headers())
    assert result.status_code==200,result.text
    assert [r['id'] for r in result.json()['items']]==['old-order']


async def test_archived_customers_honor_dates_without_inventing_missing_starts(app,client):
    app.include_router(router)
    _,buyer,_=await seed(app)
    sessions,settings,_=context(app)
    async with sessions() as session,session.begin():
        state=await session.get(CustomerBotState,(buyer,settings.interface_bot_id))
        day=state.started_at.astimezone(ZoneInfo('Europe/Moscow')).date().isoformat()
        session.add(Customer(telegram_id=99999,is_test=True,name='Unknown historical start'))
    base=PREFIX+'/customers?workspace=true&is_test=true&scope=all'
    all_rows=await client.get(base,headers=admin_headers())
    selected=await client.get(base+f'&period=custom&since={day}&until={day}',headers=admin_headers())
    empty=await client.get(base+'&period=custom&since=2026-11-23&until=2026-11-23',headers=admin_headers())
    assert all_rows.status_code==selected.status_code==empty.status_code==200
    assert len(all_rows.json()['items'])==5
    assert len(selected.json()['items'])==4
    assert empty.json()['items']==[]


async def test_referral_finance_keeps_signed_ledger_adjustments():
    from gramly_partners.circles_workspace import combine
    day=datetime(2026,11,29).date()
    data=combine([(day,{'referral_finance':{'commission_micro':800000,'gramly_micro':200000,'paid':500000}}),
                  (day+timedelta(days=1),{'referral_finance':{'commission_micro':-80000,'gramly_micro':-20000,'network_fee_micro':1000}})],
                 day,day+timedelta(days=1),utcnow())
    assert data['referral_finance']=={'commission_micro':720000,'gramly_micro':180000,'paid':500000,'network_fee_micro':1000}


async def test_unattributed_finance_keeps_totals_without_a_null_referrer(app):
    from gramly_partners.circles_referral_models import ReferralEntry
    from gramly_partners.circles_workspace import MOSCOW, prepare_day
    sessions,settings,_=context(app)
    now=utcnow()
    day=now.astimezone(MOSCOW).date()
    async with sessions() as session,session.begin():
        session.add(ReferralEntry(key='unattributed-sale',customer_id=None,is_test=True,
            kind='sale',metrics={'gramly_micro':300000},at=now-timedelta(seconds=1)))
        await session.flush()
        await prepare_day(session,settings,True,day,now)
    async with sessions() as session:
        row=await session.get(AnalyticsSlice,(settings.interface_bot_id,True,day))
        assert row.payload['earnings']=={}
        assert row.payload['referral_finance']=={'gramly_micro':300000}
        assert (await read(session,settings,True))['referral_finance']=={'gramly_micro':300000}


async def test_legacy_null_referrer_slice_remains_readable():
    from gramly_partners.circles_workspace import combine
    day=datetime(2026,11,29).date()
    data=combine([(day,{'earnings':{'null':0},'referral_finance':{'gramly_micro':300000}})],
        day,day,utcnow())
    assert data['referral_finance']=={'gramly_micro':300000}
    assert data['referrers']==[]


async def test_report_budget_limits_fetch_before_materializing_rows():
    from gramly_partners.circles_workspace import MAX_ROWS, rows
    class Session:
        async def execute(self,query):
            assert query._limit_clause.value==2
            return [(1,),(2,)]
    with pytest.raises(ValueError,match='working_set_limit'):
        await rows(Session(),select(Customer.id),[MAX_ROWS-1])


async def test_collector_reports_error_class_without_exception_payload(monkeypatch,caplog):
    from types import SimpleNamespace

    from gramly_partners import circles_analytics_collect as collector

    class Settings:
        def model_copy(self,**kwargs):return self
    class Engine:
        disposed=False
        async def dispose(self):self.disposed=True
    async def fail(*args):
        raise ValueError('private exception payload') from TimeoutError('private upstream detail')
    engine=Engine()
    monkeypatch.setattr(collector,'get_settings',Settings)
    monkeypatch.setattr(collector,'build_session_factory',lambda settings:SimpleNamespace(kw={'bind':engine}))
    monkeypatch.setattr(collector,'collect',fail)
    await collector.main()
    assert 'error_class=ValueError cause_class=TimeoutError' in caplog.text
    assert 'private' not in caplog.text
    assert engine.disposed


async def test_core_snapshot_survives_timeout_in_optional_legacy_summary(app,monkeypatch):
    import httpx

    from gramly_partners import circles_analytics_collect as collector
    from gramly_partners import worker
    from gramly_partners.maintenance import ReportSnapshot

    await seed(app)
    sessions,settings,_=context(app)
    settings.circles_analytics_enabled=True
    key=f'circles:workspace:{settings.interface_bot_id}:1'
    collection_at=utcnow()
    async def healthy(*args):return False
    async def timeout(*args):raise TimeoutError('optional summary exceeded its budget')
    clock=[0]
    async def saturated(*args):
        clock[0]+=6
        return 500
    monkeypatch.setattr(worker,'hello_busy',healthy)
    monkeypatch.setattr(collector,'publish_purchase_summary',timeout)
    monkeypatch.setattr(collector,'roll_events',saturated)
    monkeypatch.setattr(collector,'monotonic',lambda:clock[0])
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request:httpx.Response(200,json={'status':'success','data':{'result':[{'value':[0,'0']}]}}))) as client:
        with pytest.raises(TimeoutError):
            await collector.collect(sessions,client,settings,now=collection_at)
    async with sessions() as session:
        snapshot=await session.get(ReportSnapshot,key)
        assert snapshot and snapshot.payload['backfill_complete']
        assert snapshot.collected_at==collection_at
        assert (await read(session,settings,True))['overview']['started']==4
        assert clock[0]==12


async def test_three_dirty_days_fit_the_reserved_snapshot_budget(app,monkeypatch):
    from sqlalchemy import delete

    from gramly_partners import circles_workspace as workspace
    from gramly_partners.maintenance import ReportSnapshot

    await seed(app)
    sessions,settings,_=context(app)
    now=workspace.CUTOVER+timedelta(days=2)
    today=now.astimezone(workspace.MOSCOW).date()
    clock=[0]
    original=workspace.prepare_day
    async def throttled(*args):
        await original(*args)
        clock[0]+=3
    monkeypatch.setattr(workspace,'monotonic',lambda:clock[0])
    monkeypatch.setattr(workspace,'prepare_day',throttled)
    async with sessions() as session,session.begin():
        await session.execute(delete(AnalyticsDirty))
        await workspace.collect_slices(session,settings,True,now)
    async with sessions() as session:
        snapshot=await session.get(ReportSnapshot,f'circles:workspace:{settings.interface_bot_id}:1')
        assert snapshot.payload['backfill_complete']
        assert clock[0]==9
        for offset in range(3):
            row=await session.get(AnalyticsSlice,(settings.interface_bot_id,True,today-timedelta(days=offset)))
            assert row.source_at==now


async def test_current_day_is_published_before_repeated_historical_refresh(app, monkeypatch):
    from sqlalchemy import delete

    from gramly_partners import circles_workspace as workspace

    await seed(app)
    sessions, settings, _ = context(app)
    now = CUTOVER+timedelta(days=10)
    today = now.astimezone(workspace.MOSCOW).date()
    clock = [0]
    processed = []
    original = workspace.prepare_day

    async def throttled(session, settings, realm, day, at):
        processed.append(day)
        await original(session, settings, realm, day, at)
        clock[0] += 4

    monkeypatch.setattr(workspace, "monotonic", lambda: clock[0])
    monkeypatch.setattr(workspace, "prepare_day", throttled)
    async with sessions() as session, session.begin():
        await session.execute(delete(AnalyticsDirty))
        await save(session, f"circles:workspace:{settings.interface_bot_id}:1",
                   {"backfill_complete": True}, now-timedelta(days=1))
        await workspace.collect_slices(session, settings, True, now)
    assert processed[0] == today
    async with sessions() as session:
        assert (await session.get(AnalyticsSlice, (settings.interface_bot_id, True, today))).source_at == now
    # A later tick must drain the remaining history instead of requeueing the same old days.
    for offset in (15, 30):
        clock[0] = 0
        processed.clear()
        async with sessions() as session, session.begin():
            await workspace.collect_slices(session, settings, True, now+timedelta(minutes=offset))
        assert processed[0] == today
    assert set(processed) == {today, today-timedelta(days=1), today-timedelta(days=7)}
    async with sessions() as session:
        assert not list(await session.scalars(select(AnalyticsDirty).where(AnalyticsDirty.is_test)))


async def test_activity_invalidates_only_relevant_cohorts_and_finance_keeps_full_invalidation(app):
    from sqlalchemy import delete

    from gramly_partners.circles_workspace import MOSCOW, dirty

    inviter,buyer,_=await seed(app)
    sessions,_,_=context(app)
    async with sessions() as session,session.begin():
        state=await session.scalar(select(CustomerBotState).where(CustomerBotState.customer_id==buyer))
        day=state.started_at.astimezone(MOSCOW).date()
        await session.execute(delete(AnalyticsDirty))
        await dirty(session,{buyer},activity_days={buyer:{day+timedelta(days=3)}})
        assert list(await session.scalars(select(AnalyticsDirty.day)))==[]
        for offset in (1,7,30):
            await dirty(session,{buyer},activity_days={buyer:{day+timedelta(days=offset)}})
            assert list(await session.scalars(select(AnalyticsDirty.day)))==[day]
            await session.execute(delete(AnalyticsDirty))
        await dirty(session,{buyer},activity_days={},firsts_changed={buyer})
        assert day in list(await session.scalars(select(AnalyticsDirty.day)))
        await session.execute(delete(AnalyticsDirty))
        await dirty(session,{buyer})
        assert day in list(await session.scalars(select(AnalyticsDirty.day)))


async def test_initial_history_is_limited_to_three_days(app):
    from sqlalchemy import delete

    from gramly_partners.circles_workspace import MOSCOW
    from gramly_partners.maintenance import ReportSnapshot

    await seed(app)
    sessions,settings,_=context(app)
    now=utcnow()
    async with sessions() as session,session.begin():
        await session.execute(delete(AnalyticsDirty))
        await session.execute(delete(AnalyticsSlice))
        await session.execute(delete(ReportSnapshot).where(ReportSnapshot.key==f'circles:workspace:{settings.interface_bot_id}:1'))
        await collect_slices(session,settings,True,now)
    async with sessions() as session:
        days=list(await session.scalars(select(AnalyticsSlice.day)))
        assert len(days)==min(3,(now.astimezone(MOSCOW).date()-CUTOVER.astimezone(MOSCOW).date()).days+1)


async def test_repeat_shop_does_not_rebuild_old_cohort_but_late_retention_does(app):
    from sqlalchemy import delete

    from gramly_partners.circles_analytics_collect import roll_events
    from gramly_partners.circles_analytics_models import AnalyticsEvent
    from gramly_partners.circles_workspace import MOSCOW

    _,buyer,_=await seed(app)
    sessions,_,_=context(app)
    async with sessions() as session,session.begin():
        state=await session.scalar(select(CustomerBotState).where(CustomerBotState.customer_id==buyer))
        day=state.started_at.astimezone(MOSCOW).date()
        for key,kind,offset,expected in [('first-shop','shop',2,True),('repeat-shop','shop',2,False),
                                         ('ordinary-active','active',2,False),('late-retention','active',1,True)]:
            await session.execute(delete(AnalyticsDirty))
            session.add(AnalyticsEvent(id=key,customer_id=buyer,is_test=True,kind=kind,
                at=state.started_at+timedelta(days=offset),data={}))
            assert await roll_events(session,utcnow())==1
            assert (day in list(await session.scalars(select(AnalyticsDirty.day))))==expected


async def test_referral_ledger_updates_buyer_and_entry_days_without_rebuilding_recipient_cohort(app):
    from sqlalchemy import delete

    from gramly_partners.circles_referral_models import ReferralEntry
    from gramly_partners.circles_workspace import MOSCOW

    inviter,buyer,_=await seed(app)
    sessions,settings,_=context(app)
    now=utcnow()
    async with sessions() as session,session.begin():
        state=await session.get(CustomerBotState,(inviter,settings.interface_bot_id))
        state.started_at=CUTOVER
        entry=ReferralEntry(key='sale-commission',customer_id=inviter,is_test=True,kind='sale',
            order_id='new-order',metrics={'commission_micro':800000},at=now)
        session.add(entry)
        await session.flush()
        await session.execute(delete(AnalyticsDirty))
        await financial_fact(session,'referral',str(entry.id))
        days=set(await session.scalars(select(AnalyticsDirty.day)))
        buyer_state=await session.get(CustomerBotState,(buyer,settings.interface_bot_id))
        assert buyer_state.started_at.astimezone(MOSCOW).date() in days
        assert now.astimezone(MOSCOW).date() in days
        assert CUTOVER.astimezone(MOSCOW).date() not in days


@pytest.mark.parametrize('stored_size,payload_size,allowed', [(9, 9, True), (17, 1, False), (1, 17, False)])
async def test_prepared_period_above_old_limit_streams_with_a_finite_memory_budget(stored_size, payload_size, allowed):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from gramly_partners import circles_workspace as workspace

    now = utcnow()
    row = SimpleNamespace(day=now.astimezone(workspace.MOSCOW).date(), source_at=now,
                          payload={'padding': 'x' * (payload_size * 1024 * 1024)})

    class Stream:
        closed = False
        def __aiter__(self):
            async def values():
                yield row
            return values()
        async def close(self):
            self.closed = True

    stream = Stream()
    session = SimpleNamespace(execute=AsyncMock(), scalar=AsyncMock(return_value=stored_size * 1024 * 1024),
                              scalars=AsyncMock(return_value=[]), get=AsyncMock(return_value=None),
                              stream_scalars=AsyncMock(return_value=stream))
    settings = SimpleNamespace(interface_bot_id=123)
    if allowed:
        report = await workspace.read(session, settings, False, 'today')
        assert report['overview']['started'] == 0
        assert report['coverage']['prepared'] is False
        query = session.stream_scalars.call_args.args[0]
        assert query.get_execution_options()['yield_per'] == 1
    else:
        with pytest.raises(HTTPException) as error:
            await workspace.read(session, settings, False, 'today')
        assert error.value.status_code == 422
    assert stream.closed == (stored_size <= 16)
    assert session.execute.call_args_list[0].args[0].text == "SET LOCAL statement_timeout='500ms'"
    assert session.execute.call_args_list[1].args[0].text == "SET LOCAL lock_timeout='50ms'"


async def test_real_prepared_period_larger_than_eight_mib_remains_readable(app):
    from json import dumps

    from gramly_partners.circles_workspace import MOSCOW

    sessions, settings, _ = context(app)
    now = utcnow()
    lower, upper = bounds('since', now=now)
    days = (upper - lower).days + 1
    padding = 'x' * (9 * 1024 * 1024 // days)
    async with sessions() as session, session.begin():
        for offset in range(days):
            payload = {'padding': padding, 'activity': [{'id': offset + 1, 'active': 1}]}
            session.add(AnalyticsSlice(interface_bot_id=settings.interface_bot_id, is_test=True,
                day=lower + timedelta(days=offset), payload=payload, size_bytes=len(dumps(payload)), source_at=now))
        await save(session, f'circles:workspace:{settings.interface_bot_id}:1',
                   {'financial_complete': True, 'referrals_complete': True, 'backfill_complete': True}, now)
    async with sessions() as session:
        report = await read(session, settings, True)
    assert report['coverage']['prepared'] and report['coverage']['financial']
    assert not report['stale'] and report['overview']['active'] == days
    assert report['until'] == now.astimezone(MOSCOW).date().isoformat()


async def test_fresh_pending_finance_keeps_last_prepared_numbers_visible(app):
    from gramly_partners.circles_workspace import MOSCOW
    from gramly_partners.maintenance import ReportSnapshot

    await seed(app)
    sessions, settings, _ = context(app)
    now = utcnow()
    today = now.astimezone(MOSCOW).date()
    async with sessions() as session, session.begin():
        saved = await session.get(ReportSnapshot, f'circles:workspace:{settings.interface_bot_id}:1')
        saved.collected_at = now
        saved.payload = {**saved.payload, 'financial_complete': True, 'referrals_complete': True}
        session.add(AnalyticsDirty(is_test=True, day=today))
    async with sessions() as session:
        report = await read(session, settings, True, 'today')
        assert report['coverage']['pending_days'] == [today.isoformat()]
        assert report['coverage']['financial'] and report['coverage']['referrals']
        assert not report['coverage']['behavior']
    async with sessions() as session, session.begin():
        item = await session.get(AnalyticsSlice, (settings.interface_bot_id, True, today))
        item.source_at = now - timedelta(minutes=21)
    async with sessions() as session:
        report = await read(session, settings, True, 'today')
        assert report['coverage']['pending_old']
        assert not report['coverage']['financial'] and not report['coverage']['referrals']
