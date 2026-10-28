from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from prometheus_client import Gauge
from sqlalchemy.dialects import postgresql

from gramly_welcome import hello_capacity, queue_metrics
from gramly_welcome.bot_deletion import BATCH_SIZE, deletion_batches
from gramly_welcome.metrics import QUEUE_DEPTH, QUEUE_METRICS_UPDATED
from gramly_welcome.workers import events


class Redis:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.expirations: dict[str, int] = {}
        self.eval = AsyncMock(return_value=1)

    async def get(self, key: str) -> Any:
        return self.values.get(key)

    async def set(self, key: str, value: Any, *, nx: bool = False, **kwargs: Any) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = value
        self.expirations[key] = kwargs.get("ex", 0)
        return True


@pytest.mark.asyncio
async def test_terminal_counts_use_shared_cache_without_db(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = Redis()
    redis.values[queue_metrics.CACHE] = json.dumps({"at": time.time(), "counts": {"content_operations": 7}})
    db = AsyncMock(side_effect=AssertionError("Cached history must not query PostgreSQL"))
    monkeypatch.setattr(queue_metrics, "independent_session", db)
    await queue_metrics.sample_terminal(redis)
    await queue_metrics.sample_terminal(redis)
    assert QUEUE_DEPTH.labels("content_operations", "dead")._value.get() == 7
    assert not db.called


@pytest.mark.asyncio
async def test_terminal_measurements_use_separate_transactions_and_preserve_failed_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = Redis()
    old = json.dumps({"at": 123, "counts": {"content_operations": 37}})
    redis.values[queue_metrics.CACHE] = old
    sessions: list[Any] = []

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_: object) -> None:
            pass

        def begin(self) -> Session:
            return self

        async def execute(self, _: Any) -> None:
            pass

        async def scalar(self, _: Any) -> int:
            if len(sessions) == 3:
                raise TimeoutError()
            return 9

    def session() -> Session:
        instance = Session()
        sessions.append(instance)
        return instance

    monkeypatch.setattr(queue_metrics, "independent_session", session)
    with pytest.raises(TimeoutError):
        await queue_metrics.sample_terminal(redis)
    assert len(sessions) == 3
    assert redis.expirations[queue_metrics.LOCK] == 30
    assert redis.values[queue_metrics.CACHE] == old
    assert QUEUE_DEPTH.labels("content_operations", "dead")._value.get() == 37
    assert QUEUE_METRICS_UPDATED.labels("terminal")._value.get() == 123
    redis.eval.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_sample_does_not_replace_last_good_value(monkeypatch: pytest.MonkeyPatch) -> None:
    QUEUE_DEPTH.labels("content_operations", "actionable").set(37)
    QUEUE_METRICS_UPDATED.labels("active").set(123)
    monkeypatch.setattr(queue_metrics, "independent_session", lambda: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(TimeoutError):
        await queue_metrics.sample_active()
    assert QUEUE_DEPTH.labels("content_operations", "actionable")._value.get() == 37
    assert QUEUE_METRICS_UPDATED.labels("active")._value.get() == 123


@pytest.mark.asyncio
async def test_cold_failed_diagnostics_expose_staleness(monkeypatch: pytest.MonkeyPatch) -> None:
    updated = Gauge("test_updated", "Test", ("kind",), registry=None)
    stopping = asyncio.Event()
    redis = SimpleNamespace(aclose=AsyncMock())

    async def fail_terminal(*_: Any) -> None:
        stopping.set()
        raise TimeoutError()

    monkeypatch.setattr(queue_metrics, "QUEUE_METRICS_UPDATED", updated)
    monkeypatch.setattr(queue_metrics, "diagnostic_redis", lambda: redis)
    monkeypatch.setattr(queue_metrics, "sample_active", AsyncMock(side_effect=TimeoutError()))
    monkeypatch.setattr(queue_metrics, "sample_terminal", fail_terminal)
    await queue_metrics.metrics_loop(stopping)
    assert updated.labels("active")._value.get() == 0
    assert updated.labels("terminal")._value.get() == 0
    redis.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_diagnostic_timeout_does_not_cancel_connection_cleanup_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopping = asyncio.Event()
    redis = SimpleNamespace(aclose=AsyncMock())
    timeout = asyncio.timeout
    second_cancellation = []
    cleaned = False

    async def sample() -> None:
        nonlocal cleaned
        try:
            async with asyncio.timeout(2.5):
                try:
                    await asyncio.sleep(1)
                finally:
                    try:
                        # Model asyncpg graceful close after the query deadline.
                        await asyncio.sleep(0.02)
                        cleaned = True
                    except asyncio.CancelledError:
                        second_cancellation.append(True)
                        raise
        finally:
            stopping.set()

    monkeypatch.setattr(asyncio, "timeout", lambda seconds: timeout(seconds / 100))
    monkeypatch.setattr(queue_metrics, "diagnostic_redis", lambda: redis)
    monkeypatch.setattr(queue_metrics, "sample_active", sample)
    monkeypatch.setattr(queue_metrics, "sample_terminal", AsyncMock())
    await queue_metrics.metrics_loop(stopping)
    assert cleaned
    assert not second_cancellation
    redis.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_metrics_do_not_block_event_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    claimed = asyncio.Event()
    sampled = asyncio.Event()

    async def failing_metrics(stopping: asyncio.Event) -> None:
        sampled.set()
        while not stopping.is_set():
            await asyncio.sleep(0.01)  # A stalled sampler must not occupy ingestion.

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_: object) -> None:
            pass

    async def claim(*args: Any, **kwargs: Any) -> list[Any]:
        await sampled.wait()
        claimed.set()
        raise asyncio.CancelledError()

    monkeypatch.setattr(events, "metrics_loop", failing_metrics)
    monkeypatch.setattr(events, "session_factory", Session)
    monkeypatch.setattr(events, "claim_inbox_batch", claim)
    monkeypatch.setattr(events, "get_settings", lambda: SimpleNamespace(worker_batch_size=10, worker_concurrency=2, separate_owner_worker=True))
    monkeypatch.setattr(events, "WorkerHealth", lambda *_: SimpleNamespace(start=lambda: SimpleNamespace(shutdown=lambda: None), mark=lambda *_: None))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(events.serve(), timeout=1)
    assert claimed.is_set()


@pytest.mark.asyncio
async def test_view_pressure_check_is_cached_and_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = Redis()
    check = AsyncMock(return_value=False)
    monkeypatch.setattr(hello_capacity, "hello_is_delayed", check)
    assert await hello_capacity.view_capacity_available(redis)
    assert await hello_capacity.view_capacity_available(redis)
    assert check.await_count == 1
    redis.values.clear()
    check.side_effect = TimeoutError()
    assert not await hello_capacity.view_capacity_available(redis)


@pytest.mark.asyncio
async def test_view_pressure_rejects_analysis_without_consuming_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import view_bot
    reserve = AsyncMock()
    send = AsyncMock()
    monkeypatch.setattr(view_bot, "view_capacity_available", AsyncMock(return_value=False))
    monkeypatch.setattr(view_bot, "_reserve_analysis", reserve)
    monkeypatch.setattr(view_bot, "_send", send)
    assert not await view_bot._admit_analysis(11, 11)
    reserve.assert_not_awaited()
    assert send.await_args is not None
    assert "приостановлен" in send.await_args.args[1]


def test_every_cleanup_batch_is_bounded_and_operations_delete_leaves_first() -> None:
    statements = deletion_batches(123)
    for _name, statement in statements:
        sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[no-untyped-call]
        assert f"LIMIT {BATCH_SIZE}" in sql
        assert "RETURNING" in sql
    operation = dict(statements)["operations"]
    sql = str(operation.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[no-untyped-call]
    assert "NOT (EXISTS" in sql
    assert "depends_on_operation_id" in sql
    assert "AS MATERIALIZED" in sql and "LIMIT 50" in sql
    assert "JOIN cleanup_flows" in sql
