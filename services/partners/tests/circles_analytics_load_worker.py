"""Separate collector process for the opt-in isolated-database load check."""
import asyncio
import json
import os
import sys
import time
from datetime import UTC, datetime

import httpx

from gramly_partners import worker
from gramly_partners.circles_analytics_collect import collect
from gramly_partners.config import Settings
from gramly_partners.db import build_session_factory


async def healthy(*_):
    return False


def response(request):
    query = request.url.params.get("query", "")
    result = ([{"value": [time.time(), "2" if "kube_deployment_spec_replicas" in query else "0"]}]
              if "partners_hello_paused" in query or "kube_deployment_spec_replicas" in query else [])
    return httpx.Response(200, json={"status": "success", "data": {"result": result}})


async def main():
    settings = Settings(database_url=os.environ["PARTNERS_TEST_DATABASE_URL"],
                        interface_bot_token="123456:test-only",
                        circles_analytics_enabled=os.environ["BENCH_ANALYTICS_ENABLED"] == "1",
                        circles_conversion_enabled=os.environ.get("PARTNERS_CONVERSION_LOAD_CHECK") == "1")
    if os.environ.get("BENCH_REFERRALS") == "1":
        settings.circles_referrals_started_at = datetime.now(UTC)
    assert "_test" in settings.database_url.split("?")[0]
    worker.hello_busy = healthy
    sessions = build_session_factory(settings.model_copy(update={"database_pool_size": 1}))
    try:
        print("READY", flush=True)
        assert sys.stdin.readline().strip() == "GO"
        started = time.perf_counter()
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client, asyncio.timeout(30):
            collected = await collect(sessions, client, settings)
        assert collected == settings.circles_analytics_enabled
        print(json.dumps({"collected": collected, "pool_size": sessions.kw["bind"].pool.size(),
                          "overflow": max(0, sessions.kw["bind"].pool.overflow()),
                          "wall_seconds": time.perf_counter() - started}), flush=True)
    finally:
        await sessions.kw["bind"].dispose()


if __name__ == "__main__":
    asyncio.run(main())
