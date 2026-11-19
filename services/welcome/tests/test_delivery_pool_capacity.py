from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from redis.asyncio import Redis
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import create_async_engine

from gramly_welcome import scenarios
from gramly_welcome.config import Settings
from gramly_welcome.crypto import TokenKeyring
from gramly_welcome.telegram_client import telegram_clients
from gramly_welcome.workers import delivery


class Session:
    async def __aenter__(self) -> Session:
        return self

    async def __aexit__(self, *_: Any) -> None:
        pass

    async def execute(self, _statement: Any) -> Any:
        return SimpleNamespace(one_or_none=lambda: (1, 2))


@pytest.mark.parametrize("timeout_stage", ["lookup", "lock", "send"])
async def test_only_unstarted_operations_are_deferred_on_pool_timeout(
    monkeypatch: pytest.MonkeyPatch, timeout_stage: str,
) -> None:
    calls = 0

    class LookupSession(Session):
        async def execute(self, statement: Any) -> Any:
            nonlocal calls
            calls += 1
            if timeout_stage == "lookup" and calls == 1:
                raise PoolTimeout("pool exhausted")
            return await super().execute(statement)

    @asynccontextmanager
    async def lock(*_: Any) -> Any:
        if timeout_stage == "lock":
            raise PoolTimeout("pool exhausted")
        yield

    send = AsyncMock(side_effect=PoolTimeout("already entered send"))
    defer = AsyncMock()
    monkeypatch.setattr(delivery, "session_factory", LookupSession)
    monkeypatch.setattr(scenarios, "execution_lock", lock)
    monkeypatch.setattr(delivery, "_process_operation_unlocked", send)
    monkeypatch.setattr(delivery, "defer_operation", defer)
    settings = Settings(flow_scenarios_enabled=True)
    if timeout_stage == "send":
        with pytest.raises(PoolTimeout):
            await delivery._process_operation(42, "worker", settings, None, None, None)  # type: ignore[arg-type]
        defer.assert_not_awaited()
    else:
        await delivery._process_operation(42, "worker", settings, None, None, None)  # type: ignore[arg-type]
        send.assert_not_awaited()
        assert defer.await_args is not None
        assert defer.await_args.args[1:] == (42, "worker")
        assert defer.await_args.kwargs == {"delay_seconds": 1, "error": "database_capacity"}


@pytest.mark.parametrize("real_pool", [False, True])
async def test_slow_sends_cannot_exhaust_execution_pool_or_starve_other_queues(
    monkeypatch: pytest.MonkeyPatch, real_pool: bool,
) -> None:
    url = os.getenv("WELCOME_TEST_DATABASE_URL")
    if real_pool and not url:
        pytest.skip("PostgreSQL required")
    engine = create_async_engine(url, pool_size=4, max_overflow=0, pool_timeout=.02) if real_pool and url else None
    pending = list(range(16))
    stop_callbacks: list[Any] = []
    active = maximum = finished = other_claims = 0
    sent: list[int] = []
    limits: list[int] = []
    settings = Settings(flow_scenarios_enabled=True, owner_database_pool_size=4,
                        delivery_concurrency=16, delivery_lanes="urgent", worker_poll_seconds=.05)

    async def claim(_session: Any, **kwargs: Any) -> list[Any]:
        limit = kwargs["limit"]
        limits.append(limit)
        items, pending[:] = pending[:limit], pending[limit:]
        return [SimpleNamespace(id=identity) for identity in items]

    async def other(_session: Any, **_kwargs: Any) -> list[Any]:
        nonlocal other_claims
        other_claims += 1
        return []

    async def send(identity: int, **_kwargs: Any) -> None:
        nonlocal active, maximum, finished
        active += 1
        maximum = max(maximum, active)
        try:
            # One direct-primary slot belongs to the concurrent timer loop.
            if engine is None and active > settings.owner_database_pool_size - 1:
                raise PoolTimeout("slow sends exhausted the pool")
            if engine is not None:
                async with scenarios.execution_lock(identity + 1, identity + 1):
                    await asyncio.sleep(.05)
            else:
                await asyncio.sleep(.01)
            sent.append(identity)
        finally:
            active -= 1
            finished += 1
            if finished == 16:
                stop_callbacks[0]()

    async def leased(work: Any, *_args: Any) -> None:
        await work

    monkeypatch.setattr(delivery, "get_settings", lambda: settings)
    if engine is not None:
        monkeypatch.setattr(scenarios, "get_settings", lambda: settings.model_copy(update={"owner_database_url": url}))
        monkeypatch.setattr(scenarios, "owner_engine", lambda: engine)
    monkeypatch.setattr(Redis, "from_url", lambda *_a, **_k: SimpleNamespace(aclose=AsyncMock()))
    monkeypatch.setattr(delivery, "TelegramRateLimiter", lambda *_a, **_k: None)
    monkeypatch.setattr(delivery, "ObjectStorage", lambda *_a: None)
    monkeypatch.setattr(TokenKeyring, "parse", lambda *_a: None)
    monkeypatch.setattr(delivery, "WorkerHealth", lambda *_a: SimpleNamespace(
        start=lambda: SimpleNamespace(shutdown=lambda: None), mark=lambda *_a, **_k: None))
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler",
                        lambda _signal, callback: stop_callbacks.append(callback))
    monkeypatch.setattr(delivery, "session_factory", Session)
    for name in ("scenario_timer_loop", "delivery_metrics_loop", "album_notifications_loop"):
        monkeypatch.setattr(delivery, name, AsyncMock())
    monkeypatch.setattr(delivery, "claim_operation_batch", claim)
    monkeypatch.setattr(delivery, "_process_operation", send)
    for name in ("claim_delivery_batch", "claim_join_request_batch", "claim_activation_batch"):
        monkeypatch.setattr(delivery, name, other)
    monkeypatch.setattr(delivery, "run_leased", leased)
    monkeypatch.setattr(telegram_clients, "close", AsyncMock())

    reserved = await engine.connect() if engine is not None else None
    try:
        await asyncio.wait_for(delivery.serve(), timeout=2)
    finally:
        if reserved is not None:
            await reserved.close()
        if engine is not None:
            await engine.dispose()

    assert sorted(sent) == list(range(16))
    assert maximum == 3
    assert limits and max(limits) <= 3
    assert other_claims > 0


async def test_mass_approvals_leave_room_for_a_new_greeting(monkeypatch: pytest.MonkeyPatch) -> None:
    approvals_started, greeting_sent = asyncio.Event(), asyncio.Event()
    stop_callbacks: list[Any] = []
    active = maximum = 0
    greeting_claimed = False
    limits: list[int] = []
    settings = Settings(delivery_concurrency=16, delivery_lanes="urgent", worker_poll_seconds=.05)

    async def empty(_session: Any, **_kwargs: Any) -> list[Any]:
        return []

    async def approvals(_session: Any, **kwargs: Any) -> list[Any]:
        limits.append(kwargs["limit"])
        return [SimpleNamespace(id=i) for i in range(kwargs["limit"])]

    async def approve(_id: int, **_kwargs: Any) -> None:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        if active == 4:
            approvals_started.set()
        try:
            await greeting_sent.wait()
        finally:
            active -= 1

    async def greeting(_session: Any, **_kwargs: Any) -> list[Any]:
        nonlocal greeting_claimed
        if not approvals_started.is_set() or greeting_claimed:
            return []
        greeting_claimed = True
        return [SimpleNamespace(id=999)]

    async def send(_id: int, **_kwargs: Any) -> None:
        assert active == 4  # None of the blocked approvals needed to complete first.
        greeting_sent.set()
        stop_callbacks[0]()

    async def leased(work: Any, *_args: Any) -> None:
        await work

    monkeypatch.setattr(delivery, "get_settings", lambda: settings)
    monkeypatch.setattr(Redis, "from_url", lambda *_a, **_k: SimpleNamespace(aclose=AsyncMock()))
    monkeypatch.setattr(delivery, "TelegramRateLimiter", lambda *_a, **_k: None)
    monkeypatch.setattr(delivery, "ObjectStorage", lambda *_a: None)
    monkeypatch.setattr(TokenKeyring, "parse", lambda *_a: None)
    monkeypatch.setattr(delivery, "WorkerHealth", lambda *_a: SimpleNamespace(
        start=lambda: SimpleNamespace(shutdown=lambda: None), mark=lambda *_a, **_k: None))
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler",
                        lambda _signal, callback: stop_callbacks.append(callback))
    monkeypatch.setattr(delivery, "session_factory", Session)
    for name in ("scenario_timer_loop", "delivery_metrics_loop", "album_notifications_loop"):
        monkeypatch.setattr(delivery, name, AsyncMock())
    monkeypatch.setattr(delivery, "claim_operation_batch", empty)
    monkeypatch.setattr(delivery, "claim_activation_batch", empty)
    monkeypatch.setattr(delivery, "claim_join_request_batch", approvals)
    monkeypatch.setattr(delivery, "_process_join_request", approve)
    monkeypatch.setattr(delivery, "claim_delivery_batch", greeting)
    monkeypatch.setattr(delivery, "_process_delivery", send)
    monkeypatch.setattr(delivery, "run_leased", leased)
    monkeypatch.setattr(telegram_clients, "close", AsyncMock())
    try:
        await asyncio.wait_for(delivery.serve(), timeout=1)
    finally:
        greeting_sent.set()
    assert greeting_claimed and maximum == 4
    assert limits and max(limits) <= 4
