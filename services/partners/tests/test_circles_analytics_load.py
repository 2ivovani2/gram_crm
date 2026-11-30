"""Opt-in benchmark: real SQL writer and separate collector overlap handler load."""
import asyncio
import json
import os
import statistics
import sys
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_circles import catalog, context, tap

from gramly_partners import circles_analytics as analytics
from gramly_partners.circles_analytics_models import AnalyticsSlice
from gramly_partners.circles_models import ClipAccess, Customer, CustomerBotState
from gramly_partners.circles_workspace import CUTOVER
from gramly_partners.db import build_session_factory

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.environ.get("PARTNERS_ANALYTICS_LOAD_CHECK") != "1",
               reason="Opt in on an otherwise idle, isolated test database")]


async def test_video_handler_with_concurrent_analytics(app, monkeypatch, tmp_path):
    sessions, settings, keys = context(app)
    settings.circles_conversion_enabled = os.environ.get("PARTNERS_CONVERSION_LOAD_CHECK") == "1"
    settings.circles_direct_sales = True
    if os.environ.get("BENCH_REFERRALS") == "1":
        settings.circles_referrals_started_at = datetime.now(UTC)
        settings.circles_referrals_enabled = True
        settings.circles_referral_admin_id = 999
    clip, _, _, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        session.add(ClipAccess(customer_id=user.id, clip_id=clip))
        # The prepared workspace must see the same bot/cohort as the real handler.
        session.add_all(Customer(id=10000+i, telegram_id=20000+i, is_test=True) for i in range(500))
        await session.flush()
        session.add_all(CustomerBotState(customer_id=10000+i, interface_bot_id=settings.interface_bot_id,
            started_at=max(CUTOVER+timedelta(days=1),datetime.now(UTC)-timedelta(days=178)), snapshot={}) for i in range(500))
    root = Path(__file__).resolve().parents[3]
    source_path = os.pathsep.join([str(root / "services/partners/src"), str(root / "shared"), os.environ.get("PYTHONPATH", "")])
    timings = {False: [], True: []}
    phases = []
    for phase, enabled in enumerate((False, True, False, True)):
        monkeypatch.setattr(analytics, "queue", deque())
        monkeypatch.setattr(analytics, "size", 0)
        settings.circles_analytics_enabled = enabled
        for _ in range(40):
            await tap(sessions, settings, keys, 301, f"clip:{clip}")
        writer = build_session_factory(settings.model_copy(update={"database_pool_size": 1}))
        if enabled:
            buffer = SimpleNamespace(info={"circles_analytics_enabled": True}, in_nested_transaction=lambda: False)
            for i in range(500):
                user = SimpleNamespace(id=10000 + i, is_test=True)
                analytics.stage(buffer, user, "active", key=f"burst:{phase}:{i}:active")
                analytics.stage(buffer, user, "view", key=f"burst:{phase}:{i}:view", clip_id=clip)
            analytics.committed(buffer)
        # Keep interpreter startup/cache effects identical, including the disabled baseline.
        child = await asyncio.create_subprocess_exec(sys.executable,
            str(Path(__file__).with_name("circles_analytics_load_worker.py")),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "PYTHONPATH": source_path, "BENCH_ANALYTICS_ENABLED": str(int(enabled))})
        try:
            async with asyncio.timeout(20):
                assert await child.stdout.readline() == b"READY\n"
            began = perf_counter()
            samples = []

            async def actions(samples, began):
                for _ in range(500):
                    tick = perf_counter()
                    await tap(sessions, settings, keys, 301, f"clip:{clip}")
                    samples.append((perf_counter() - tick) * 1000)
                return perf_counter() - began

            async def background(child, writer, enabled, began):
                if enabled:
                    await analytics.flush(writer)
                child.stdin.write(b"GO\n")
                await child.stdin.drain()
                child.stdin.close()
                async with asyncio.timeout(35):
                    raw, errors = await child.communicate()
                assert child.returncode == 0, errors.decode()[-500:]
                result = json.loads(raw)
                assert result["collected"] == enabled and result["pool_size"] == 1 and result["overflow"] == 0
                return {"finished_after_seconds": perf_counter() - began, **result}

            main_seconds, result = await asyncio.gather(actions(samples, began), background(child, writer, enabled, began))
            if enabled:
                async with sessions() as session:
                    prepared = await session.scalars(select(AnalyticsSlice.payload).where(
                        AnalyticsSlice.interface_bot_id == settings.interface_bot_id, AnalyticsSlice.is_test).limit(180))
                    assert sum(len(row.get("people", [])) for row in prepared) >= 500
            timings[enabled].extend(samples)
            phases.append({"enabled": enabled, "main_seconds": main_seconds, "background": result,
                           "p95_ms": statistics.quantiles(samples, n=100)[94]})
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()
            await writer.kw["bind"].dispose()
    summary = {str(k): {"samples": len(v), "p50_ms": statistics.median(v),
                       "p95_ms": statistics.quantiles(v, n=100)[94]} for k, v in timings.items()}
    summary.update(p95_ratio=summary["True"]["p95_ms"] / summary["False"]["p95_ms"], phases=phases,
        main_pool_size=sessions.kw["bind"].pool.size(), main_overflow=max(0, sessions.kw["bind"].pool.overflow()),
        writer_pool_size=1, collector_pool_size=1, collector_processes=1, collector_cpu_limit_emulated=False,
        isolated_database=True, real_telegram_network=False, samples_per_phase=500)
    output = Path(os.environ.get("PARTNERS_ANALYTICS_LOAD_OUTPUT", str(tmp_path)))
    output.mkdir(parents=True, exist_ok=True)
    (output / "concurrent-load.json").write_text(json.dumps(summary, indent=2))
    assert all(p["background"]["finished_after_seconds"] < p["main_seconds"] for p in phases if p["enabled"])
    assert summary["main_overflow"] == 0
    assert summary["p95_ratio"] <= 1.10, summary
