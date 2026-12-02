"""Opt-in regression budget on an isolated database, with real campaign SQL."""
import asyncio
import json
import os
import statistics
from contextvars import ContextVar
from pathlib import Path
from time import perf_counter

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import func, select
from test_circles import tap
from test_circles_campaigns import setup

from gramly_partners import circles_campaigns as campaigns
from gramly_partners.circles_campaign_models import Campaign, CampaignPublication, CampaignRecipient
from gramly_partners.circles_models import ClipAccess, Customer
from gramly_partners.models import utcnow

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.environ.get('PARTNERS_ENGAGEMENT_LOAD_CHECK') != '1',
    reason='Opt in on an idle isolated PostgreSQL database')]


@pytest.mark.parametrize('news', [False, True])
async def test_bot_p95_with_campaign_scheduler(app, monkeypatch, tmp_path, news):
    sessions, settings, keys, now, clip, _ = await setup(app, monkeypatch)
    monkeypatch.setattr(campaigns, "utcnow", utcnow)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        session.add(ClipAccess(customer_id=user.id, clip_id=clip, access_kind='permanent'))
        session.add_all(Customer(telegram_id=100000+i, interface_bot_id=settings.interface_bot_id, is_test=True,
            last_activity_at=user.last_activity_at, views=1, opted_in=True) for i in range(500))
        if news:
            campaign = Campaign(kind='clip', interface_bot_id=settings.interface_bot_id, is_test=True, ready_at=now)
            session.add(campaign)
            await session.flush()
            session.add(CampaignPublication(interface_bot_id=settings.interface_bot_id, is_test=True,
                kind='clip', resource_id=clip, campaign_id=campaign.id))
    timings = {False: [], True: []}
    phases = []
    scope = ContextVar('campaign_load_scope', default='main')
    sql = {'main': {'round_trips': 0, 'elapsed_ms': 0}, 'scheduler': {'round_trips': 0, 'elapsed_ms': 0}}

    def before_sql(connection, cursor, statement, parameters, context, executemany):
        context._campaign_load = (scope.get(), perf_counter())

    def after_sql(connection, cursor, statement, parameters, context, executemany):
        source, began = context._campaign_load
        sql[source]['round_trips'] += 1
        sql[source]['elapsed_ms'] += (perf_counter() - began) * 1000

    engine = sessions.kw['bind'].sync_engine
    sql_event.listen(engine, 'before_cursor_execute', before_sql)
    sql_event.listen(engine, 'after_cursor_execute', after_sql)
    try:
        # Counterbalance time/queue growth: both modes occur once early and once
        # late. Keep the same 1000 samples per mode and the strict 10% budget.
        for enabled in (False, True, True, False):
            settings.circles_campaigns_enabled = enabled
            for _ in range(40):
                await tap(sessions, settings, keys, 301, f'clip:{clip}')
            done = asyncio.Event()
            tick_count = 0
            sql_before = {key: dict(value) for key, value in sql.items()}
            loop = asyncio.get_running_loop()
            async def background(done=done, loop=loop):
                nonlocal tick_count
                while not done.is_set():
                    next_tick = loop.time()+campaigns.PLANNING_INTERVAL_SECONDS
                    token = scope.set('scheduler')
                    try:
                        await campaigns.tick(sessions, settings, keys)
                    finally:
                        scope.reset(token)
                    tick_count += 1
                    try:
                        await asyncio.wait_for(done.wait(), max(0, next_tick-loop.time()))
                    except TimeoutError:
                        pass
            task = asyncio.create_task(background())
            samples = []
            phase_started = perf_counter()
            pacing_delay = 0.0
            # A local DB can finish 500 actions before two real planner ticks.
            # Bound offered traffic identically in both modes, outside each
            # measured action. Slow CI actions already exceed this schedule.
            minimum_phase_seconds = 6.0
            try:
                for sample in range(500):
                    started = perf_counter()
                    await tap(sessions, settings, keys, 301, f'clip:{clip}')
                    samples.append((perf_counter()-started)*1000)
                    delay = phase_started+(sample+1)*minimum_phase_seconds/500-perf_counter()
                    if delay > 0:
                        pacing_delay += delay
                        await asyncio.sleep(delay)
            finally:
                done.set()
                await task
            timings[enabled].extend(samples)
            phases.append({'enabled': enabled, 'scheduler_ticks': tick_count,
                'actual_phase_seconds': perf_counter()-phase_started, 'pacing_delay_seconds': pacing_delay,
                'p95_ms': statistics.quantiles(samples, n=100)[94],
                'sql': {key: {metric: sql[key][metric] - sql_before[key][metric] for metric in value}
                        for key, value in sql.items()}})
    finally:
        sql_event.remove(engine, 'before_cursor_execute', before_sql)
        sql_event.remove(engine, 'after_cursor_execute', after_sql)
    summary = {str(k): {'samples': len(v), 'p50_ms': statistics.median(v),
                        'p95_ms': statistics.quantiles(v, n=100)[94]} for k,v in timings.items()}
    async with sessions() as session:
        queued_count = await session.scalar(select(func.count()).select_from(CampaignRecipient))
    summary.update(queued_recipients=queued_count, phases=phases, p95_ratio=summary['True']['p95_ms']/summary['False']['p95_ms'],
        planning_interval_seconds=campaigns.PLANNING_INTERVAL_SECONDS,
        offered_load={'maximum_actions_per_second': 500/minimum_phase_seconds,
                      'minimum_phase_seconds': minimum_phase_seconds, 'pacing_outside_measured_action': True},
        isolated_database=True, real_telegram_network=False, main_pool_size=sessions.kw['bind'].pool.size(),
        overflow=max(0,sessions.kw['bind'].pool.overflow()), shared_global_campaign_rps=1)
    output=Path(os.environ.get('PARTNERS_ENGAGEMENT_LOAD_OUTPUT', str(tmp_path))) / ('news' if news else 'recurring')
    output.mkdir(exist_ok=True,parents=True)
    (output/'campaign-load.json').write_text(json.dumps(summary,indent=2))
    print(json.dumps(summary, separators=(',', ':'), sort_keys=True), flush=True)
    assert queued_count >= 2, summary
    assert summary['overflow']==0
    assert summary['p95_ratio'] <= 1.10, summary
