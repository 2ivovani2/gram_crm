"""Opt-in regression budget on an isolated database, with real campaign SQL."""
import asyncio
import json
import os
import statistics
from pathlib import Path
from time import perf_counter

import pytest
from sqlalchemy import func, select
from test_circles import tap
from test_circles_campaigns import setup

from gramly_partners import circles_campaigns as campaigns
from gramly_partners.circles_campaign_models import CampaignRecipient
from gramly_partners.circles_models import ClipAccess, Customer
from gramly_partners.models import utcnow

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.environ.get('PARTNERS_ENGAGEMENT_LOAD_CHECK') != '1',
    reason='Opt in on an idle isolated PostgreSQL database')]


async def test_bot_p95_with_campaign_scheduler(app, monkeypatch, tmp_path):
    sessions, settings, keys, now, clip, _ = await setup(app, monkeypatch)
    monkeypatch.setattr(campaigns, "utcnow", utcnow)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        session.add(ClipAccess(customer_id=user.id, clip_id=clip, access_kind='permanent'))
        session.add_all(Customer(telegram_id=100000+i, interface_bot_id=settings.interface_bot_id, is_test=True,
            last_activity_at=user.last_activity_at, views=1, opted_in=True) for i in range(500))
    timings = {False: [], True: []}
    phases = []
    for enabled in (False, True, False, True):
        settings.circles_campaigns_enabled = enabled
        for _ in range(40):
            await tap(sessions, settings, keys, 301, f'clip:{clip}')
        done = asyncio.Event()
        tick_count = 0
        async def background(done=done):
            nonlocal tick_count
            while not done.is_set():
                await campaigns.tick(sessions, settings, keys)
                tick_count += 1
                try:
                    await asyncio.wait_for(done.wait(), 1)
                except TimeoutError:
                    pass
        task = asyncio.create_task(background())
        samples = []
        try:
            for _ in range(500):
                started = perf_counter()
                await tap(sessions, settings, keys, 301, f'clip:{clip}')
                samples.append((perf_counter()-started)*1000)
        finally:
            done.set()
            await task
        timings[enabled].extend(samples)
        phases.append({'enabled': enabled, 'scheduler_ticks': tick_count,
                       'p95_ms': statistics.quantiles(samples, n=100)[94]})
    summary = {str(k): {'samples': len(v), 'p50_ms': statistics.median(v),
                        'p95_ms': statistics.quantiles(v, n=100)[94]} for k,v in timings.items()}
    async with sessions() as session:
        queued_count = await session.scalar(select(func.count()).select_from(CampaignRecipient))
    assert queued_count >= 2
    summary.update(queued_recipients=queued_count, phases=phases, p95_ratio=summary['True']['p95_ms']/summary['False']['p95_ms'],
        isolated_database=True, real_telegram_network=False, main_pool_size=sessions.kw['bind'].pool.size(),
        overflow=max(0,sessions.kw['bind'].pool.overflow()), shared_global_campaign_rps=1)
    output=Path(os.environ.get('PARTNERS_ENGAGEMENT_LOAD_OUTPUT', str(tmp_path)))
    output.mkdir(exist_ok=True,parents=True)
    (output/'campaign-load.json').write_text(json.dumps(summary,indent=2))
    assert summary['overflow']==0
    assert summary['p95_ratio'] <= 1.10, summary
