from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gramly_welcome import app_api
from gramly_welcome.config import Settings, get_settings
from gramly_welcome.db import session_dependency
from gramly_welcome.idempotency import StoredResponse
from gramly_welcome.main import app
from gramly_welcome.models import ManagedBot, Owner
from gramly_welcome.owner_repository import AudienceCaptchaConflictError
from gramly_welcome.web_sessions import AuthenticatedWebSession


@pytest.fixture
def captcha_api(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, dict[str, Any]]]:
    bot = ManagedBot(id=8, owner_id=7, is_active=True, audience_captcha_enabled=False,
        audience_captcha_text="Подтвердите, что вы человек.", audience_captcha_button_text="✅ Я человек",
        audience_captcha_revision=0)
    responses: dict[str, StoredResponse] = {}
    state: dict[str, Any] = {"calls": [], "responses": responses, "bot": bot}

    class Session:
        async def scalar(self, statement: Any) -> ManagedBot | None:
            params = statement.compile().params
            assert params["owner_id_1"] == 7
            return bot if params["id_1"] == 8 and bot.owner_id == 7 else None

    async def sessions() -> AsyncIterator[Session]:
        yield Session()

    async def csrf(_session: object, _session_id: uuid.UUID, token: str) -> bool:
        return token == "valid-csrf"

    async def setter(_session: object, *, owner_id: int, bot_id: int, enabled: bool,
                     text: str | None = None, button_text: str | None = None,
                     revision: int | None = None) -> ManagedBot:
        if revision is not None and revision != bot.audience_captcha_revision:
            raise AudienceCaptchaConflictError("Настройка уже изменилась")
        state["calls"].append((owner_id, bot_id, enabled))
        bot.audience_captcha_enabled = enabled
        bot.audience_captcha_text = text if text is not None else bot.audience_captcha_text
        bot.audience_captcha_button_text = button_text if button_text is not None else bot.audience_captcha_button_text
        bot.audience_captcha_revision += 1
        return bot

    async def claim(_session: object, *, owner_id: int, key: str, payload: object) -> StoredResponse | None:
        assert owner_id == 7
        return responses.get(key)

    async def store(_session: object, *, owner_id: int, key: str, status: int, body: dict[str, Any]) -> None:
        responses[key] = StoredResponse(status, body)

    auth = AuthenticatedWebSession(session_id=uuid.uuid4(), owner=Owner(id=7, telegram_id=42),
        expires_at=datetime.now(UTC) + timedelta(hours=1))
    app.dependency_overrides[session_dependency] = sessions
    app.dependency_overrides[get_settings] = lambda: Settings(interface_bot_token="123:test")
    app.dependency_overrides[app_api.required_channel_user] = lambda: app_api.CurrentWebUser(auth)
    monkeypatch.setattr(app_api, "csrf_token_valid", csrf)
    monkeypatch.setattr(app_api, "set_audience_captcha", setter)
    monkeypatch.setattr(app_api, "claim_request", claim)
    monkeypatch.setattr(app_api, "store_response", store)
    with TestClient(app) as client:
        yield client, state
    app.dependency_overrides.clear()


def test_owned_toggle_uses_shared_setter_and_replays_without_second_mutation(
    captcha_api: tuple[TestClient, dict[str, Any]],
) -> None:
    client, state = captcha_api
    headers = {"X-CSRF-Token": "valid-csrf", "Idempotency-Key": "toggle-1"}
    response = client.patch("/api/v1/bots/8/audience-captcha", headers=headers, json={"enabled": True})
    assert response.status_code == 200
    assert response.json() == {"bot_id": 8, "audience_captcha_enabled": True,
                               "audience_captcha_text": "Подтвердите, что вы человек.",
                               "audience_captcha_button_text": "✅ Я человек", "audience_captcha_revision": 1}
    repeated = client.patch("/api/v1/bots/8/audience-captcha", headers=headers, json={"enabled": True})
    assert repeated.json() == response.json()
    assert state["calls"] == [(7, 8, True)]
    state["bot"].owner_id = 9
    transferred = client.patch("/api/v1/bots/8/audience-captcha", headers=headers, json={"enabled": True})
    assert transferred.status_code == 404
    assert state["calls"] == [(7, 8, True)]


def test_toggle_enforces_csrf_ownership_and_boolean_input(captcha_api: tuple[TestClient, dict[str, Any]]) -> None:
    client, state = captcha_api
    headers = {"X-CSRF-Token": "valid-csrf", "Idempotency-Key": "toggle-1"}
    assert client.patch("/api/v1/bots/8/audience-captcha", headers={"Idempotency-Key": "x"},
                        json={"enabled": True}).status_code == 422
    assert client.patch("/api/v1/bots/8/audience-captcha", headers={**headers, "X-CSRF-Token": "invalid"},
                        json={"enabled": True}).status_code == 403
    assert client.patch("/api/v1/bots/9/audience-captcha", headers=headers, json={"enabled": True}).status_code == 404
    assert client.patch("/api/v1/bots/8/audience-captcha", headers=headers, json={"enabled": "yes"}).status_code == 422
    assert state["calls"] == []


def test_custom_captcha_template_and_revision_conflict(captcha_api: tuple[TestClient, dict[str, Any]]) -> None:
    client, state = captcha_api
    headers = {"X-CSRF-Token": "valid-csrf", "Idempotency-Key": "custom-1"}
    result = client.patch("/api/v1/bots/8/audience-captcha", headers=headers,
        json={"enabled": True, "text": "Мне есть 18", "button_text": "Подтверждаю", "revision": 0})
    assert result.status_code == 200 and result.json()["audience_captcha_revision"] == 1
    assert state["bot"].audience_captcha_button_text == "Подтверждаю"
    stale = client.patch("/api/v1/bots/8/audience-captcha",
        headers={**headers, "Idempotency-Key": "custom-stale"},
        json={"enabled": True, "text": "Не перезаписывать", "revision": 0})
    assert stale.status_code == 409 and state["bot"].audience_captcha_text == "Мне есть 18"
    invalid = client.patch("/api/v1/bots/8/audience-captcha", headers=headers,
        json={"enabled": True, "button_text": "x" * 65})
    assert invalid.status_code == 422
