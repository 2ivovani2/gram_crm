from __future__ import annotations

import asyncio
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gramly_welcome import storage
from gramly_welcome.resilience import CircuitOpen


async def test_open_circuit_does_not_create_a_temporary_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage, "s3_circuit", SimpleNamespace(enter=AsyncMock(side_effect=CircuitOpen("s3"))))
    temporary_file = Mock()
    monkeypatch.setattr(tempfile, "mkstemp", temporary_file)
    client = object.__new__(storage.ObjectStorage)
    with pytest.raises(CircuitOpen):
        async with client.materialize(SimpleNamespace(original_name="file.mp4")):
            pytest.fail("An open circuit must reject materialization")
    temporary_file.assert_not_called()


@pytest.mark.parametrize("operation", ["materialize", "delete_many"])
async def test_cancelled_storage_io_keeps_its_slot_until_the_thread_exits(
    monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    started, finish = threading.Event(), threading.Event()
    paths: list[Path] = []
    bulkhead = asyncio.Semaphore(1)
    monkeypatch.setattr(storage, "_storage_bulkhead", bulkhead)
    monkeypatch.setattr(storage, "s3_circuit", SimpleNamespace(
        enter=AsyncMock(return_value=False), success=AsyncMock(), failure=AsyncMock(),
    ))
    client = object.__new__(storage.ObjectStorage)

    def download(_media: object, path: Path) -> None:
        paths.append(path)
        path.write_bytes(b"first chunk")
        started.set()
        assert finish.wait(2), "Test did not release the storage thread"
        path.write_bytes(b"last chunk")

    def delete(_keys: list[str]) -> None:
        started.set()
        assert finish.wait(2), "Test did not release the storage thread"

    monkeypatch.setattr(client, "_download", download)
    monkeypatch.setattr(client, "_delete_many", delete)

    async def run() -> None:
        if operation == "materialize":
            async with client.materialize(SimpleNamespace(original_name="file.mp4")):
                pytest.fail("Cancellation must not yield a partially downloaded file")
        else:
            await client.delete_many(["unreferenced-test-object"])

    task = asyncio.create_task(run())
    try:
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert all(path.exists() for path in paths)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(bulkhead.acquire(), .02)
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert all(not path.exists() for path in paths)
        await asyncio.wait_for(bulkhead.acquire(), .1)
        bulkhead.release()
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)
