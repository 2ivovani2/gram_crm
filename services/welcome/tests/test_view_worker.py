from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from gramly_welcome.metrics import (
    VIEW_COLLECTION_FAILURES,
    VIEW_LAST_SUCCESS_AGE,
    VIEW_QUEUE_AGE,
    VIEW_QUEUE_DEPTH,
)
from gramly_welcome.models import InboxEvent
from gramly_welcome.workers import view
from gramly_welcome.workers.health import WorkerHealth


@pytest.mark.asyncio
async def test_view_batch_orders_each_person_without_blocking_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeline: list[str] = []

    async def process(event: InboxEvent, _worker_id: str, _attempts: int) -> None:
        timeline.append(f"start:{event.update_id}")
        if event.update_id == 10:
            await asyncio.sleep(0.02)
        timeline.append(f"finish:{event.update_id}")

    async def leased(work: object, *_args: object, **_kwargs: object) -> None:
        await cast(Awaitable[None], work)

    monkeypatch.setattr(view, "process_claimed_event", process)
    monkeypatch.setattr(view, "run_leased", leased)
    events = [
        cast(InboxEvent, SimpleNamespace(id=1, actor_id=1, update_id=20, received_at=datetime.now(UTC))),
        cast(InboxEvent, SimpleNamespace(id=2, actor_id=2, update_id=30, received_at=datetime.now(UTC))),
        cast(InboxEvent, SimpleNamespace(id=3, actor_id=1, update_id=10, received_at=datetime.now(UTC))),
    ]

    await view.process_view_batch(events, "view:test", 3)

    assert timeline.index("start:10") < timeline.index("finish:10") < timeline.index("start:20")
    assert timeline.index("start:30") < timeline.index("finish:10")


@pytest.mark.asyncio
async def test_view_metrics_separate_pending_work_from_collection_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)

    class Session:
        calls = 0

        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        def begin(self) -> Any:
            return self

        async def execute(self, _query: object) -> SimpleNamespace:
            if str(_query).startswith("SET LOCAL"):
                return SimpleNamespace()
            self.calls += 1
            row = (2, now - timedelta(seconds=30)) if self.calls == 1 else (1, now - timedelta(seconds=40))
            return SimpleNamespace(
                one_or_none=lambda: row,
                one=lambda: row,
            )

        async def scalar(self, _query: object) -> int | datetime:
            self.calls += 1
            return 3 if self.calls == 3 else now - timedelta(minutes=4)

    monkeypatch.setattr(view, "independent_session", Session)
    await view.refresh_view_metrics()

    assert VIEW_QUEUE_DEPTH._value.get() == 3
    assert 40 <= VIEW_QUEUE_AGE._value.get() < 42
    assert VIEW_COLLECTION_FAILURES._value.get() == 3
    assert 240 <= VIEW_LAST_SUCCESS_AGE._value.get() < 242


@pytest.mark.asyncio
async def test_view_refills_slots_while_slow_analysis_is_running(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import hello_capacity
    pressure = AsyncMock(return_value=False)
    monkeypatch.setattr(hello_capacity, "view_capacity_available", pressure)
    slow = asyncio.Event()
    fifth = asyncio.Event()
    stopping = asyncio.Event()
    pending = [cast(InboxEvent, SimpleNamespace(id=i, actor_id=i, update_id=i)) for i in range(5)]
    running = peak = 0

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            pass

    async def claim(_session: object, *, limit: int, **_kwargs: object) -> list[InboxEvent]:
        selected = pending[:limit]
        del pending[:limit]
        return selected

    async def process(events: list[InboxEvent], _worker: str, _attempts: int) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        if events[0].id == 0:
            await slow.wait()
        elif events[0].id == 4:
            fifth.set()
        running -= 1

    monkeypatch.setattr(view, "session_factory", Session)
    monkeypatch.setattr(view, "claim_inbox_batch", claim)
    monkeypatch.setattr(view, "process_view_batch", process)
    health = cast(WorkerHealth, SimpleNamespace(mark=lambda *_args, **_kwargs: None))
    worker = asyncio.create_task(view.consume_view_queue("test", 3, stopping, 0.01, health))
    try:
        await asyncio.wait_for(fifth.wait(), timeout=1)
        assert not slow.is_set() and peak <= view.VIEW_CONCURRENCY
        pressure.assert_not_awaited()
        stopping.set()
        await asyncio.sleep(0.02)
        assert not worker.done(), "Shutdown must drain the running analysis"
    finally:
        stopping.set()
        slow.set()
        await asyncio.wait_for(worker, timeout=1)


@pytest.mark.asyncio
async def test_view_timeout_requeues_without_waiting_for_lease_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    retries: list[str] = []
    event = cast(InboxEvent, SimpleNamespace(id=1, actor_id=1, update_id=1, received_at=datetime.now(UTC)))

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_args: object) -> None:
            pass

    async def process(*_args: object) -> None:
        await asyncio.sleep(10)

    async def leased(work: Awaitable[None], *_args: object, **_kwargs: object) -> None:
        async with asyncio.timeout(0.01):
            await work

    async def retry(_session: object, _event: object, _worker: str, error: str, _attempts: int) -> None:
        retries.append(error)

    monkeypatch.setattr(view, "session_factory", Session)
    monkeypatch.setattr(view, "process_claimed_event", process)
    monkeypatch.setattr(view, "run_leased", leased)
    monkeypatch.setattr(view, "retry_inbox_event", retry)
    await view.process_view_batch([event], "test", 3)
    assert retries == ["TimeoutError"]
