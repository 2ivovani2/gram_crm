from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import AnswerCallbackQuery

from gramly_welcome.crypto import TokenKeyring
from gramly_welcome.models import InboxEvent
from gramly_welcome.workers import events as event_worker


class Transaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_args: object) -> None:
        return None


class Session:
    async def __aenter__(self) -> Session:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    def begin(self) -> Transaction:
        return Transaction()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["", "telegram", "network", "timeout", "business"])
async def test_client_callback_ack_is_neutral_and_independent_of_business(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    open_sessions = 0

    class ReadSession(Session):
        async def __aenter__(self) -> ReadSession:
            nonlocal open_sessions
            open_sessions += 1
            return self

        async def __aexit__(self, *_args: object) -> None:
            nonlocal open_sessions
            open_sessions -= 1

        async def scalar(self, _statement: object) -> str:
            return "ciphertext"

    async def ack(callback_id: str, **kwargs: object) -> None:
        assert callback_id == "callback-id" and not kwargs
        assert open_sessions == 0
        if failure == "telegram":
            raise TelegramAPIError(method=AnswerCallbackQuery(callback_query_id=callback_id), message="expired")
        if failure == "network":
            raise OSError("fake network error")
        if failure == "timeout":
            await asyncio.sleep(5)

    pool = SimpleNamespace(acquire=AsyncMock(return_value=("cache-key", SimpleNamespace(answer_callback_query=ack))),
                           release=AsyncMock())
    process = AsyncMock(side_effect=RuntimeError("business") if failure == "business" else None)
    finish, retry = AsyncMock(), AsyncMock()
    monkeypatch.setattr(event_worker, "session_factory", ReadSession)
    monkeypatch.setattr(event_worker, "telegram_clients", pool)
    monkeypatch.setattr(TokenKeyring, "parse",
                        lambda _: SimpleNamespace(decrypt=lambda _: "fake-token"))
    monkeypatch.setattr(event_worker, "process_event", process)
    monkeypatch.setattr(event_worker, "finish_inbox_event", finish)
    monkeypatch.setattr(event_worker, "retry_inbox_event", retry)
    event = cast(InboxEvent, SimpleNamespace(bot_id=7, id=1, attempts=1,
                 payload={"callback_query": {"id": "callback-id", "data": "consent:fake:⭐"}}))
    await asyncio.wait_for(event_worker.process_claimed_event(event, "worker:test", 3), timeout=3)
    process.assert_awaited_once()
    pool.release.assert_awaited_once_with("cache-key")
    assert open_sessions == 0
    if failure == "business":
        retry.assert_awaited_once()
        finish.assert_not_awaited()
    else:
        finish.assert_awaited_once()
        retry.assert_not_awaited()


@pytest.mark.asyncio
async def test_claimed_batch_respects_concurrency(monkeypatch: pytest.MonkeyPatch) -> None:
    active = 0
    maximum = 0

    async def fake_process(_event: InboxEvent, _worker_id: str, _max_attempts: int) -> None:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0.01)
        active -= 1

    monkeypatch.setattr(event_worker, "process_claimed_event", fake_process)
    claimed = [
        cast(
            InboxEvent,
            SimpleNamespace(bot_id=7, payload={"message": {}}, id=index, update_id=index),
        )
        for index in range(12)
    ]

    await event_worker.process_claimed_batch(
        claimed,
        worker_id="worker:test",
        max_attempts=3,
        concurrency=4,
    )

    assert active == 0
    assert maximum == 4


@pytest.mark.asyncio
async def test_claimed_batch_preserves_owner_bot_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    processed: list[int] = []

    async def fake_process(event: InboxEvent, _worker_id: str, _max_attempts: int) -> None:
        processed.append(event.update_id)

    monkeypatch.setattr(event_worker, "process_claimed_event", fake_process)
    claimed = [
        cast(
            InboxEvent,
            SimpleNamespace(
                bot_id=None,
                payload={"message": {}},
                id=index,
                update_id=update_id,
            ),
        )
        for index, update_id in enumerate((30, 10, 20))
    ]

    await event_worker.process_claimed_batch(
        claimed,
        worker_id="worker:test",
        max_attempts=3,
        concurrency=4,
    )

    assert processed == [10, 20, 30]


@pytest.mark.asyncio
async def test_interface_event_uses_native_owner_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    consume = AsyncMock()
    finish = AsyncMock(return_value=True)
    legacy_processor = AsyncMock()
    monkeypatch.setattr(event_worker, "session_factory", Session)
    monkeypatch.setattr(event_worker, "process_interface_update", consume)
    monkeypatch.setattr(event_worker, "finish_inbox_event", finish)
    monkeypatch.setattr(event_worker, "process_event", legacy_processor)
    event = cast(
        InboxEvent,
        SimpleNamespace(
            id=9,
            bot_id=None,
            update_id=100,
            attempts=1,
            payload={"update_id": 100, "message": {}},
        ),
    )

    await event_worker.process_claimed_event(event, "worker:native", 3)

    consume.assert_awaited_once_with(event.payload)
    finish.assert_awaited_once()
    legacy_processor.assert_not_awaited()


@pytest.mark.asyncio
async def test_claimed_batch_bulk_completes_unsupported_client_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bulk_finish = AsyncMock(return_value=2)
    process_one = AsyncMock()
    monkeypatch.setattr(event_worker, "session_factory", Session)
    monkeypatch.setattr(event_worker, "finish_inbox_events", bulk_finish)
    monkeypatch.setattr(event_worker, "process_claimed_event", process_one)
    ignored = [
        cast(InboxEvent, SimpleNamespace(bot_id=7, payload={"poll": {}}, id=1)),
        cast(InboxEvent, SimpleNamespace(bot_id=7, payload={"edited_channel_post": {}}, id=2)),
    ]
    actionable = cast(InboxEvent, SimpleNamespace(bot_id=7, payload={"message": {}}, id=3))

    await event_worker.process_claimed_batch(
        [*ignored, actionable],
        worker_id="worker:test",
        max_attempts=3,
        concurrency=2,
    )

    bulk_finish.assert_awaited_once()
    finish_call = bulk_finish.await_args
    assert finish_call is not None
    assert finish_call.args[1] == [1, 2]
    process_one.assert_awaited_once_with(actionable, "worker:test", 3)
