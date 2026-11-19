from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from time import monotonic
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from redis.asyncio import Redis

from gramly_welcome import private_subscriptions
from gramly_welcome.crypto import TokenKeyring
from gramly_welcome.metrics import OLDEST_PENDING_AGE, QUEUE_DEPTH, QUEUE_METRICS_UPDATED
from gramly_welcome.telegram_client import telegram_clients
from gramly_welcome.workers import delivery


class Transaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_: object) -> None:
        return None


class Session:
    async def __aenter__(self) -> Session:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    def begin(self) -> Transaction:
        return Transaction()

    async def execute(self, _statement: Any) -> None:
        return None

    async def scalar(self, _statement: Any) -> int:
        return 1


@pytest.mark.parametrize("metrics_fail", [False, True])
@pytest.mark.parametrize("concurrency", [1, 16])
@pytest.mark.parametrize("busy_queues", ["all", "operation"])
@pytest.mark.parametrize("album_block", [None, "sql", "telegram"])
async def test_refill_uses_slots_and_rotates_continuously_busy_urgent_queues(
    monkeypatch: pytest.MonkeyPatch, metrics_fail: bool, concurrency: int, busy_queues: str, album_block: str | None,
) -> None:
    sampled, cancelled = asyncio.Event(), asyncio.Event()
    album_started = asyncio.Event()
    processed: list[str] = []
    claims: list[tuple[str, int]] = []
    stop_callbacks: list[Any] = []
    active, maximum = 0, 0

    async def sample() -> None:
        sampled.set()
        if metrics_fail:
            raise TimeoutError()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    def make_claim(name: str) -> Any:
        async def claim(_session: Any, **kwargs: Any) -> list[Any]:
            await sampled.wait()
            if album_block is not None:
                await album_started.wait()
            claims.append((name, kwargs["limit"]))
            if busy_queues != "all" and name != busy_queues:
                return []
            return [SimpleNamespace(id=len(claims) * concurrency + i) for i in range(kwargs["limit"])]
        return claim

    def make_handler(name: str) -> Any:
        async def handler(_id: int, **kwargs: Any) -> None:
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0)
            processed.append(name)
            active -= 1
            if len(processed) == 8 * concurrency:
                stop_callbacks[0]()
        return handler

    async def leased(operation: Any, *_args: Any) -> None:
        await operation

    async def albums(_session: Any, **_kwargs: Any) -> list[tuple[int, int, int, int]]:
        if album_block == "sql":
            album_started.set()
            await asyncio.Event().wait()
        return [(1, 100, 1, 1)] if album_block == "telegram" else []

    async def notify_album(*_args: Any, **_kwargs: Any) -> None:
        album_started.set()
        await asyncio.Event().wait()

    settings = SimpleNamespace(
        valkey_url="redis://invalid", bot_rate_limit_per_second=28,
        chat_rate_limit_per_second=1, urgent_rate_reserve_per_second=8,
        token_encryption_keys="unused", delivery_lanes="urgent", delivery_concurrency=concurrency,
        worker_batch_size=100, lease_seconds=180, worker_poll_seconds=0.01,
        separate_owner_worker=True, flow_scenarios_enabled=False,
    )
    redis = SimpleNamespace(aclose=AsyncMock())
    monkeypatch.setattr(delivery, "get_settings", lambda: settings)
    monkeypatch.setattr(Redis, "from_url", lambda *_args, **_kwargs: redis)
    monkeypatch.setattr(delivery, "TelegramRateLimiter", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(delivery, "ObjectStorage", lambda *_args: object())
    monkeypatch.setattr(TokenKeyring, "parse", lambda *_args: object())
    monkeypatch.setattr(delivery, "WorkerHealth", lambda *_args: SimpleNamespace(
        start=lambda: SimpleNamespace(shutdown=lambda: None), mark=lambda *_args, **_kwargs: None,
    ))
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda _signal, callback: stop_callbacks.append(callback))
    monkeypatch.setattr(delivery, "session_factory", Session)
    monkeypatch.setattr(delivery, "finalize_due_albums", albums)
    monkeypatch.setattr(delivery, "interface_bot", lambda: SimpleNamespace(send_message=notify_album))
    monkeypatch.setattr(private_subscriptions, "queue_notice", notify_album)
    monkeypatch.setattr(delivery, "interface_dispatcher", lambda: SimpleNamespace(
        fsm=SimpleNamespace(get_context=lambda **_kwargs: SimpleNamespace(clear=AsyncMock())),
    ))
    monkeypatch.setattr(delivery, "refresh_delivery_metrics", sample)
    monkeypatch.setattr(delivery, "run_leased", leased)
    monkeypatch.setattr(telegram_clients, "close", AsyncMock())
    for name, claim_name, handler_name in (
        ("operation", "claim_operation_batch", "_process_operation"),
        ("greeting", "claim_delivery_batch", "_process_delivery"),
        ("join", "claim_join_request_batch", "_process_join_request"),
        ("activation", "claim_activation_batch", "_process_activation"),
    ):
        monkeypatch.setattr(delivery, claim_name, make_claim(name))
        monkeypatch.setattr(delivery, handler_name, make_handler(name))

    await asyncio.wait_for(delivery.serve(), timeout=1)

    expected = {"operation", "greeting", "join", "activation"} if busy_queues == "all" else {"operation"}
    assert set(processed) == expected
    assert all(processed.count(name) >= 2 for name in expected)
    assert maximum == concurrency
    assert all(0 < limit <= (max(1, concurrency // 4) if name == "join" else concurrency)
               for name, limit in claims)
    assert metrics_fail or cancelled.is_set()
    redis.aclose.assert_awaited_once()


async def test_refill_credits_jobs_finished_while_another_queue_was_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    finished = asyncio.Event()
    stop_callbacks: list[Any] = []
    activation_limits: list[int] = []

    async def operation_claim(_session: Any, **_kwargs: Any) -> list[Any]:
        return [SimpleNamespace(id=1)]

    async def operation_handler(_id: int, **_kwargs: Any) -> None:
        finished.set()

    async def greeting_claim(_session: Any, **_kwargs: Any) -> list[Any]:
        await finished.wait()
        await asyncio.sleep(0)
        return []

    async def activation_claim(_session: Any, **kwargs: Any) -> list[Any]:
        activation_limits.append(kwargs["limit"])
        stop_callbacks[0]()
        return []

    async def empty(_session: Any, **_kwargs: Any) -> list[Any]:
        return []

    async def leased(operation: Any, *_args: Any) -> None:
        await operation

    settings = SimpleNamespace(
        valkey_url="redis://invalid", bot_rate_limit_per_second=28, chat_rate_limit_per_second=1,
        urgent_rate_reserve_per_second=8, token_encryption_keys="unused", delivery_lanes="urgent",
        delivery_concurrency=2, worker_batch_size=100, lease_seconds=180, worker_poll_seconds=0.01,
        separate_owner_worker=True, flow_scenarios_enabled=False,
    )
    monkeypatch.setattr(delivery, "get_settings", lambda: settings)
    monkeypatch.setattr(Redis, "from_url", lambda *_args, **_kwargs: SimpleNamespace(aclose=AsyncMock()))
    monkeypatch.setattr(delivery, "TelegramRateLimiter", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(delivery, "ObjectStorage", lambda *_args: object())
    monkeypatch.setattr(TokenKeyring, "parse", lambda *_args: object())
    monkeypatch.setattr(delivery, "WorkerHealth", lambda *_args: SimpleNamespace(
        start=lambda: SimpleNamespace(shutdown=lambda: None), mark=lambda *_args, **_kwargs: None,
    ))
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda _signal, callback: stop_callbacks.append(callback))
    monkeypatch.setattr(delivery, "session_factory", Session)
    monkeypatch.setattr(delivery, "finalize_due_albums", empty)
    monkeypatch.setattr(delivery, "refresh_delivery_metrics", AsyncMock())
    monkeypatch.setattr(delivery, "run_leased", leased)
    monkeypatch.setattr(telegram_clients, "close", AsyncMock())
    monkeypatch.setattr(delivery, "claim_operation_batch", operation_claim)
    monkeypatch.setattr(delivery, "_process_operation", operation_handler)
    monkeypatch.setattr(delivery, "claim_delivery_batch", greeting_claim)
    monkeypatch.setattr(delivery, "claim_join_request_batch", empty)
    monkeypatch.setattr(delivery, "claim_activation_batch", activation_claim)
    await asyncio.wait_for(delivery.serve(), timeout=1)
    assert activation_limits == [2]


async def test_delivery_metrics_have_sql_and_wall_bounds_and_preserve_last_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statements = []
    now = datetime.now(UTC)

    class MetricSession(Session):
        async def execute(self, statement: Any) -> Any:
            statements.append(str(statement))
            if len(statements) == 1:
                return None
            return SimpleNamespace(one=lambda: (3, now - timedelta(seconds=10)))

    monkeypatch.setattr(delivery, "independent_session", MetricSession)
    # A contextual owner session must never be used for diagnostics.
    monkeypatch.setattr(delivery, "session_factory", lambda: pytest.fail("contextual session used"))
    await delivery.refresh_delivery_metrics()
    assert statements[0] == "SET LOCAL statement_timeout = '2s'"
    assert QUEUE_DEPTH.labels("delivery_operation", "actionable")._value.get() == 3
    assert OLDEST_PENDING_AGE.labels("delivery_operation")._value.get() >= 10
    updated = QUEUE_METRICS_UPDATED.labels("delivery")._value.get()
    assert updated > 0

    class StalledSession(Session):
        async def execute(self, _statement: Any) -> Any:
            await asyncio.Event().wait()

    monkeypatch.setattr(delivery, "independent_session", StalledSession)
    start = monotonic()
    with pytest.raises(TimeoutError):
        await delivery.refresh_delivery_metrics()
    assert 2.4 <= monotonic() - start < 3.5
    assert QUEUE_DEPTH.labels("delivery_operation", "actionable")._value.get() == 3
    assert QUEUE_METRICS_UPDATED.labels("delivery")._value.get() == updated
