from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram import Bot
from aiogram.methods import GetMe, Response, SendPhoto

from gramly_welcome import storage, telegram_client


def test_slow_stream_is_closed_before_uploading_partial_media(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]
    monkeypatch.setattr(storage, "monotonic", lambda: clock[0])
    body = Mock()

    def chunks(**_kwargs: Any) -> Iterator[bytes]:
        for _ in range(10):
            clock[0] += 9
            yield b"chunk"

    body.iter_chunks.side_effect = chunks
    client = object.__new__(storage.ObjectStorage)
    client.bucket, client.max_bytes = "test", 1024
    client.client = Mock(get_object=Mock(return_value={"Body": body}))
    target = tmp_path / "download"
    with pytest.raises(storage.ObjectStorageError, match="budget exceeded"):
        client._download(SimpleNamespace(storage_key="test", size=50), target)
    assert clock[0] == 27 and target.read_bytes() == b"chunkchunk"
    body.close.assert_called_once()


async def test_busy_storage_defers_without_leaking_slot_or_opening_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bulkhead = asyncio.Semaphore(0)
    monkeypatch.setattr(storage, "_storage_bulkhead", bulkhead)
    monkeypatch.setattr(storage, "_STORAGE_WAIT_SECONDS", 0.01)
    circuit = SimpleNamespace(enter=AsyncMock(return_value=False), success=AsyncMock(), failure=AsyncMock())
    monkeypatch.setattr(storage, "s3_circuit", circuit)
    client = object.__new__(storage.ObjectStorage)
    download = Mock()
    monkeypatch.setattr(client, "_download", download)
    with pytest.raises(storage.ObjectStorageError, match="capacity is busy"):
        async with client.materialize(SimpleNamespace(original_name="test.jpg")):
            pytest.fail("No partial media may reach Telegram")
    download.assert_not_called()
    assert bulkhead.locked()
    circuit.failure.assert_not_awaited()
    circuit.success.assert_awaited_once_with(False)


async def test_telegram_timing_keeps_result_and_error_without_identifiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metric = Mock()
    monkeypatch.setattr(telegram_client, "EXTERNAL_STAGE_DURATION", metric)
    middleware = telegram_client.RequestTiming()
    bot = Bot("123456:TEST")
    try:
        result: Response[Any] = Response(ok=True, result=True)
        assert (
            await middleware(AsyncMock(return_value=result), bot, SendPhoto(chat_id=111, photo="secret-file"))
            is result
        )
        metric.labels.assert_called_with("telegram", "sendPhoto", "ok")
        error = RuntimeError("private error")
        with pytest.raises(RuntimeError) as exc:
            await middleware(AsyncMock(side_effect=error), bot, GetMe())
        assert exc.value is error
        metric.labels.assert_called_with("telegram", "other", "error")
        assert metric.labels.return_value.observe.call_count == 2
    finally:
        await bot.session.close()
