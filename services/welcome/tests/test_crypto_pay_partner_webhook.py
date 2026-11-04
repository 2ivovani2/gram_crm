"""A shared Crypto Pay application keeps Partners events out of Hello's payment queue."""
import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from gramly_welcome import api
from gramly_welcome.config import Settings, get_settings
from gramly_welcome.db import session_dependency

TOKEN = "shared-test-crypto-token"
PATH = "/welcome/payments/crypto/test-path/"
PARTNER = "gramlypartners:00000000-0000-0000-0000-000000000001"


@pytest.fixture
def application(monkeypatch: pytest.MonkeyPatch) -> tuple[FastAPI, AsyncMock]:
    app = FastAPI()
    app.include_router(api.router)

    async def no_database() -> AsyncIterator[object]:
        yield object()

    app.dependency_overrides[session_dependency] = no_database
    app.dependency_overrides[get_settings] = lambda: Settings(
        crypto_pay_api_token=TOKEN, crypto_pay_webhook_secret="test-path")
    register = AsyncMock(return_value=True)
    monkeypatch.setattr(api, "register_payment_event", register)
    return app, register


def event(invoice_payload: object, *, old: bool = False) -> dict[str, object]:
    at = datetime.now(UTC) - timedelta(days=365) if old else datetime.now(UTC)
    return {"update_id": 42, "update_type": "invoice_paid", "request_date": at.isoformat(),
            "payload": {"invoice_id": 77, "payload": invoice_payload}}


def encoded(value: dict[str, object]) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def signature(raw: bytes) -> str:
    return hmac.new(hashlib.sha256(TOKEN.encode()).digest(), raw, hashlib.sha256).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize("old", [False, True])
async def test_signed_partner_invoice_is_acked_without_hello_database_or_queue(
    application: tuple[FastAPI, AsyncMock], old: bool,
) -> None:
    app, register = application
    raw = encoded(event(PARTNER, old=old))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://hello.test") as client:
        response = await client.post(PATH, content=raw, headers={"Crypto-Pay-API-Signature": signature(raw)})
    assert response.status_code == 200 and response.json() == {"ok": True}
    register.assert_not_awaited()


@pytest.mark.asyncio
async def test_partner_prefix_never_bypasses_signature_or_webhook_path_secret(
    application: tuple[FastAPI, AsyncMock],
) -> None:
    app, register = application
    raw = encoded(event(PARTNER, old=True))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://hello.test") as client:
        invalid = await client.post(PATH, content=raw + b" ", headers={"Crypto-Pay-API-Signature": signature(raw)})
        wrong_path = await client.post(PATH.replace("test-path", "wrong"), content=raw,
                                       headers={"Crypto-Pay-API-Signature": signature(raw)})
    assert invalid.status_code == 403 and wrong_path.status_code == 404
    register.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["invoice_id", "request_date", "invalid_date", "payload", "update_type"])
async def test_partner_prefix_still_requires_existing_structural_validation(
    application: tuple[FastAPI, AsyncMock], broken: str,
) -> None:
    app, register = application
    value = event(PARTNER)
    if broken == "invoice_id":
        value["payload"] = {"payload": PARTNER}
    elif broken == "invalid_date":
        value["request_date"] = "not-a-date"
    elif broken == "payload":
        value["payload"] = PARTNER
    elif broken == "update_type":
        value["update_type"] = "other"
    else:
        value.pop(broken)
    raw = encoded(value)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://hello.test") as client:
        response = await client.post(PATH, content=raw, headers={"Crypto-Pay-API-Signature": signature(raw)})
    assert response.status_code == 400
    register.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["00000000-0000-0000-0000-000000000002", "wallet:101:00000000-0000-0000-0000-000000000003"])
@pytest.mark.parametrize("created", [False, True])
async def test_ordinary_hello_invoice_registration_preserves_raw_bytes_and_response(
    application: tuple[FastAPI, AsyncMock], payload: str, created: bool,
) -> None:
    app, register = application
    register.return_value = created
    raw = encoded(event(payload))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://hello.test") as client:
        response = await client.post(PATH, content=raw, headers={"Crypto-Pay-API-Signature": signature(raw)})
    assert response.status_code == 200 and response.json() == {"ok": True}
    register.assert_awaited_once()
    assert register.await_args is not None
    assert register.await_args.kwargs == {"provider": "crypto_pay", "event_key": "42",
                                          "provider_reference": "77", "raw_body": raw}


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["00000000-0000-0000-0000-000000000002", "wallet:101:00000000-0000-0000-0000-000000000003"])
async def test_ordinary_hello_invoice_freshness_rejection_is_unchanged(
    application: tuple[FastAPI, AsyncMock], payload: str,
) -> None:
    app, register = application
    raw = encoded(event(payload, old=True))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://hello.test") as client:
        response = await client.post(PATH, content=raw, headers={"Crypto-Pay-API-Signature": signature(raw)})
    assert response.status_code == 400 and response.json() == {"detail": "Stale Crypto Pay webhook"}
    register.assert_not_awaited()
