from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from gramly_welcome import api
from gramly_welcome.config import Settings, get_settings
from gramly_welcome.db import session_dependency
from gramly_welcome.main import app
from gramly_welcome.repository import BotWebhookIdentity


class FakeSession:
    async def rollback(self) -> None:
        return None

    async def commit(self) -> None:
        return None


@pytest.fixture
def client() -> Iterator[TestClient]:
    async def session_override() -> AsyncIterator[FakeSession]:
        yield FakeSession()

    app.dependency_overrides[session_dependency] = session_override
    app.dependency_overrides[get_settings] = lambda: Settings(
        interface_webhook_secret="interface-secret", max_webhook_body_bytes=1024
    )
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_interface_webhook_accepts_and_reports_duplicate(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def fake_insert(*_args: object, **_kwargs: object) -> bool:
        nonlocal calls
        calls += 1
        return calls == 1

    monkeypatch.setattr(api, "insert_inbox_event", fake_insert)
    headers = {"X-Telegram-Bot-Api-Secret-Token": "interface-secret"}
    first = client.post("/welcome/webhook/", headers=headers, json={"update_id": 42, "message": {}})
    duplicate = client.post("/welcome/webhook/", headers=headers, json={"update_id": 42, "message": {}})

    assert first.status_code == 200
    assert first.json() == {"ok": True, "duplicate": False}
    assert duplicate.json() == {"ok": True, "duplicate": True}


def test_interface_webhook_rejects_bad_secret(client: TestClient) -> None:
    response = client.post("/welcome/webhook/", json={"update_id": 1})
    assert response.status_code == 403


def test_view_webhook_is_separate_and_secret_protected(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.dependency_overrides[get_settings] = lambda: Settings(
        interface_webhook_secret="interface-secret",
        view_bot_token="123:token",
        view_webhook_secret="view-secret",
    )
    inserted: list[tuple[str, int | None]] = []

    async def fake_insert(*_args: object, **kwargs: object) -> bool:
        inserted.append((str(kwargs["source_key"]), cast(int | None, kwargs["bot_id"])))
        return True

    monkeypatch.setattr(api, "insert_inbox_event", fake_insert)
    assert client.post("/welcome/view/webhook/", json={"update_id": 7}).status_code == 403
    response = client.post(
        "/welcome/view/webhook/",
        headers={"X-Telegram-Bot-Api-Secret-Token": "view-secret"},
        json={"update_id": 7},
    )
    assert response.status_code == 200
    assert inserted == [("view", None)]


def test_webhook_rejects_large_body(client: TestClient) -> None:
    response = client.post(
        "/welcome/webhook/",
        headers={"X-Telegram-Bot-Api-Secret-Token": "interface-secret"},
        json={"update_id": 1, "padding": "x" * 2048},
    )
    assert response.status_code == 413


def test_webhook_rejects_invalid_update(client: TestClient) -> None:
    response = client.post(
        "/welcome/webhook/",
        headers={"X-Telegram-Bot-Api-Secret-Token": "interface-secret"},
        json={"message": {}},
    )
    assert response.status_code == 400


def test_client_webhook_validates_both_secrets(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    public_id = uuid.uuid4()

    async def fake_bot(*_args: object, **_kwargs: object) -> BotWebhookIdentity:
        return BotWebhookIdentity(7, public_id, "path-secret", "header-secret")

    async def fake_insert(*_args: object, **_kwargs: object) -> bool:
        return True

    monkeypatch.setattr(api, "find_active_bot", fake_bot)
    monkeypatch.setattr(api, "insert_inbox_event", fake_insert)
    response = client.post(
        f"/welcome/client/{public_id}/path-secret/",
        headers={"X-Telegram-Bot-Api-Secret-Token": "header-secret"},
        json={"update_id": 99},
    )
    assert response.status_code == 200

    wrong_path = client.post(
        f"/welcome/client/{public_id}/wrong/",
        headers={"X-Telegram-Bot-Api-Secret-Token": "header-secret"},
        json={"update_id": 99},
    )
    assert wrong_path.status_code == 404


def test_database_outage_returns_503(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unavailable(*_args: object, **_kwargs: object) -> bool:
        raise OperationalError("insert", {}, RuntimeError("offline"))

    monkeypatch.setattr(api, "insert_inbox_event", unavailable)
    response = client.post(
        "/welcome/webhook/",
        headers={"X-Telegram-Bot-Api-Secret-Token": "interface-secret"},
        json={"update_id": 1},
    )
    assert response.status_code == 503


@pytest.mark.parametrize("source", ["interface", "view", "client"])
def test_synchronous_commit_timeout_returns_503_and_rolls_back(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    rolled_back = False
    public_id = uuid.uuid4()

    class WaitingSession(FakeSession):
        async def commit(self) -> None:
            await asyncio.Event().wait()

        async def rollback(self) -> None:
            nonlocal rolled_back
            rolled_back = True

    async def session_override() -> AsyncIterator[WaitingSession]:
        yield WaitingSession()

    async def fake_insert(*_args: object, **_kwargs: object) -> bool:
        return True

    async def fake_bot(*_args: object, **_kwargs: object) -> BotWebhookIdentity:
        return BotWebhookIdentity(7, public_id, "path-secret", "header-secret")

    app.dependency_overrides[session_dependency] = session_override
    app.dependency_overrides[get_settings] = lambda: Settings(
        interface_webhook_secret="interface-secret", view_bot_token="123:token", view_webhook_secret="view-secret",
    )
    monkeypatch.setattr(api, "find_active_bot", fake_bot)
    monkeypatch.setattr(api, "insert_inbox_event", fake_insert)
    monkeypatch.setattr(api, "WEBHOOK_STORE_TIMEOUT_SECONDS", 0.02)
    path, secret = {
        "interface": ("/welcome/webhook/", "interface-secret"),
        "view": ("/welcome/view/webhook/", "view-secret"),
        "client": (f"/welcome/client/{public_id}/path-secret/", "header-secret"),
    }[source]
    response = client.post(path,
        headers={"X-Telegram-Bot-Api-Secret-Token": secret}, json={"update_id": 101})
    assert response.status_code == 503 and rolled_back


def test_cutover_pause_returns_503_before_processing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def must_not_lookup(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("paused ingestion must not query webhook state")

    app.dependency_overrides[get_settings] = lambda: Settings(
        interface_webhook_secret="interface-secret",
        accept_webhooks=False,
    )
    monkeypatch.setattr(api, "find_active_bot", must_not_lookup)

    interface = client.post(
        "/welcome/webhook/",
        headers={"X-Telegram-Bot-Api-Secret-Token": "interface-secret"},
        json={"update_id": 1},
    )
    customer = client.post(f"/welcome/client/{uuid.uuid4()}/path-secret/", json={"update_id": 2})

    assert interface.status_code == 503
    assert customer.status_code == 503


def test_live_probe_does_not_depend_on_database(client: TestClient) -> None:
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize("lookup_delay,commit_delay", [(0.08, 0), (0.03, 0.03)])
def test_client_identity_and_commit_share_one_deadline(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, lookup_delay: float, commit_delay: float,
) -> None:
    public_id = uuid.uuid4()
    inserted = False
    rolled_back = False

    class WaitingSession(FakeSession):
        async def commit(self) -> None:
            await asyncio.sleep(commit_delay)

        async def rollback(self) -> None:
            nonlocal rolled_back
            rolled_back = True

    async def session_override() -> AsyncIterator[WaitingSession]:
        yield WaitingSession()

    async def fake_bot(*_args: object, **_kwargs: object) -> BotWebhookIdentity:
        await asyncio.sleep(lookup_delay)
        return BotWebhookIdentity(7, public_id, "path-secret", "header-secret")

    async def fake_insert(*_args: object, **_kwargs: object) -> bool:
        nonlocal inserted
        inserted = True
        return True

    app.dependency_overrides[session_dependency] = session_override
    monkeypatch.setattr(api, "find_active_bot", fake_bot)
    monkeypatch.setattr(api, "insert_inbox_event", fake_insert)
    monkeypatch.setattr(api, "WEBHOOK_STORE_TIMEOUT_SECONDS", 0.05)
    response = client.post(
        f"/welcome/client/{public_id}/path-secret/",
        headers={"X-Telegram-Bot-Api-Secret-Token": "header-secret"}, json={"update_id": 102},
    )
    assert response.status_code == 503 and rolled_back
    assert inserted == (lookup_delay < 0.05)
