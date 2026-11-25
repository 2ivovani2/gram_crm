import asyncio
import json
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet

from gramly_partners import buyer, buyer_notifications, content, payments, worker
from gramly_partners.config import Settings
from gramly_partners.models import InboxEvent


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("active", ["owner", "financial"])
async def test_stop_drains_admitted_work_before_close_and_never_starts_next_claim(monkeypatch, sig, active):
    started, release, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
    callbacks, clients, events, claims = {}, [], [], []
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", lambda sig, callback: callbacks.__setitem__(sig, callback))
    monkeypatch.setattr(loop, "remove_signal_handler", lambda _sig: True)
    monkeypatch.setattr(worker.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(worker, "SHUTDOWN_WARNING_SECONDS", .01)
    engine = SimpleNamespace(dispose=AsyncMock(side_effect=lambda: events.append("dispose")))
    class Session:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        scalar = AsyncMock(return_value=None)
    class Sessions:
        kw = {"bind": engine}
        def configure(self, **kwargs):
            self.kw.update(kwargs)
        def __call__(self):
            return Session()
    sessions = Sessions()
    monkeypatch.setattr(worker, "build_session_factory", lambda _settings: sessions)
    class Client:
        def __init__(self, **kwargs):
            self.closed = False
            clients.append(self)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            await self.aclose()
        async def aclose(self):
            self.closed = True
            events.append("client-close")
    monkeypatch.setattr(worker.httpx, "AsyncClient", Client)
    monkeypatch.setattr(worker, "Path", lambda _path: SimpleNamespace(touch=lambda: None))
    monkeypatch.setattr(worker, "hello_busy", AsyncMock(return_value=True))
    monkeypatch.setattr(worker, "update_metrics", AsyncMock())
    for module in (buyer, buyer_notifications, content):
        monkeypatch.setattr(module, "tick", AsyncMock(return_value=False))
    claimed, ticks = False, 0
    async def claim(*args, lane=None, **kwargs):
        nonlocal claimed
        claims.append(stop.is_set())
        if active == "owner" and lane == "owner" and not claimed:
            claimed = True
            return 1, "owned-lease"
        return None
    monkeypatch.setattr(worker, "claim", claim)
    async def admitted(*args, **kwargs):
        started.set()
        await release.wait()
        assert all(not client.closed for client in clients)
        events.append("commit")
    monkeypatch.setattr(worker, "process_inbox", admitted)
    async def tick(*args, **kwargs):
        nonlocal ticks
        ticks += 1
        assert not stop.is_set()
        if active == "financial":
            await admitted()
        return False
    monkeypatch.setattr(payments, "tick", tick)
    settings = Settings(interface_bot_token="test-only", public_registration_enabled=True, owner_ui_enabled=False,
                        token_encryption_keys=json.dumps({"1": Fernet.generate_key().decode()}))
    task = asyncio.create_task(worker.work(settings, stop=stop))
    try:
        await asyncio.wait_for(started.wait(), 1)
        callbacks[sig]()
        await asyncio.sleep(.03)  # A soft drain deadline must not cancel an uncertain provider operation.
        assert not task.done() and all(not client.closed for client in clients)
        assert not any(claims)
    finally:
        release.set()
        await asyncio.wait_for(task, 1)
    assert events[0] == "commit" and events.count("commit") == 1
    assert all(client.closed for client in clients) and engine.dispose.await_count == 1
    assert sessions.kw["info"] == {"owner_ui_enabled": False, "transport_settings": settings}
    if active == "financial":
        assert ticks == 1


async def test_claim_does_not_touch_database_after_stop():
    stop = asyncio.Event()
    stop.set()
    def forbidden():
        pytest.fail("A stopped worker opened a new claim transaction")
    assert await worker.claim(forbidden, InboxEvent, 60, stop=stop) is None


async def test_stop_during_claim_query_does_not_mark_row_processing():
    stop = asyncio.Event()
    row = SimpleNamespace(status="pending", attempts=0)
    class Session:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        def begin(self):
            return self
        async def scalar(self, _query, _params=None):
            stop.set()
            return row
    assert await worker.claim(Session, InboxEvent, 60, stop=stop) is None
    assert row.status == "pending" and row.attempts == 0
