from __future__ import annotations

import asyncio
import hmac
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from time import monotonic
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from .advertising import record_ad_click
from .billing import register_payment_event
from .config import Settings, get_settings
from .crypto_pay import webhook_signature_valid
from .db import session_dependency
from .metrics import PAYMENT_EVENTS, WEBHOOK_LATENCY, WEBHOOK_REQUESTS
from .repository import find_active_bot, insert_inbox_event
from .schemas import AcceptedResponse, TelegramUpdate

router = APIRouter()
WEBHOOK_STORE_TIMEOUT_SECONDS = 2.5
SessionDep = Annotated[AsyncSession, Depends(session_dependency)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


async def _bounded_body(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared:
        try:
            if int(declared) > limit:
                raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "Webhook body is too large")
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid Content-Length") from exc
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "Webhook body is too large")
    return bytes(body)


@router.get("/welcome/ad/{public_token}", include_in_schema=False)
async def advertising_click(public_token: uuid.UUID, session: SessionDep) -> Response:
    destination = await record_ad_click(session, public_token)
    if destination is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Advertising link is unavailable")
    return RedirectResponse(destination, status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.get("/welcome/ad/{public_token}/{button_index}", include_in_schema=False)
async def advertising_button_click(public_token: uuid.UUID, button_index: int, session: SessionDep) -> Response:
    destination = await record_ad_click(session, public_token, button_index)
    if destination is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Advertising link is unavailable")
    return RedirectResponse(destination, status_code=status.HTTP_307_TEMPORARY_REDIRECT)


async def _bounded_json(request: Request, limit: int) -> dict[str, object]:
    body = await _bounded_body(request, limit)
    try:
        value = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid JSON") from exc
    if not isinstance(value, dict):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Telegram update must be an object")
    return value


@router.post("/welcome/payments/crypto/{path_secret}/", include_in_schema=False)
async def crypto_pay_webhook(
    path_secret: str,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
) -> dict[str, bool]:
    if not settings.crypto_pay_webhook_secret or not hmac.compare_digest(
        path_secret, settings.crypto_pay_webhook_secret
    ):
        PAYMENT_EVENTS.labels("crypto_pay", "rejected").inc()
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    body = await _bounded_body(request, settings.max_webhook_body_bytes)
    if not webhook_signature_valid(
        settings.crypto_pay_api_token,
        body,
        request.headers.get("crypto-pay-api-signature", ""),
    ):
        PAYMENT_EVENTS.labels("crypto_pay", "rejected").inc()
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid Crypto Pay signature")
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict) or payload.get("update_type") != "invoice_paid":
            raise ValueError
        event_key = str(payload["update_id"])
        invoice_payload = payload["payload"]
        if not isinstance(invoice_payload, dict):
            raise ValueError
        invoice_id = str(invoice_payload["invoice_id"])
        request_date = datetime.fromisoformat(str(payload["request_date"]).replace("Z", "+00:00"))
        if request_date.tzinfo is None:
            request_date = request_date.replace(tzinfo=UTC)
        if isinstance(invoice_payload.get("payload"), str) and invoice_payload["payload"].startswith("gramlypartners:"):
            # The shared Crypto Pay application stays on this webhook; Partners polls its own invoices.
            return {"ok": True}
        if abs((datetime.now(UTC) - request_date).total_seconds()) > settings.crypto_pay_webhook_max_age_seconds:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Stale Crypto Pay webhook")
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        PAYMENT_EVENTS.labels("crypto_pay", "rejected").inc()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid Crypto Pay webhook") from exc
    created = await register_payment_event(
        session,
        provider="crypto_pay",
        event_key=event_key,
        provider_reference=invoice_id,
        raw_body=body,
    )
    PAYMENT_EVENTS.labels("crypto_pay", "accepted" if created else "duplicate").inc()
    return {"ok": True}


def _secret_valid(request: Request, expected: str) -> bool:
    supplied = request.headers.get("x-telegram-bot-api-secret-token", "")
    return bool(expected) and hmac.compare_digest(supplied, expected)


@asynccontextmanager
async def _webhook_store(session: AsyncSession) -> AsyncIterator[None]:
    try:
        # One deadline includes connection admission, identity lookup and COMMIT.
        # A timed-out commit remains uncertain; Telegram retries are idempotent.
        async with asyncio.timeout(WEBHOOK_STORE_TIMEOUT_SECONDS):
            yield
    except (SQLAlchemyError, TimeoutError) as exc:
        await session.rollback()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Event store unavailable") from exc


async def _accept(
    request: Request,
    session: AsyncSession,
    settings: Settings,
    *,
    source_key: str,
    bot_id: int | None,
) -> AcceptedResponse:
    try:
        update = TelegramUpdate.model_validate(await _bounded_json(request, settings.max_webhook_body_bytes))
    except ValidationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid Telegram update") from exc
    inserted = await insert_inbox_event(
        session,
        source_key=source_key,
        update_id=update.update_id,
        payload=update.as_payload(),
        bot_id=bot_id,
    )
    await session.commit()
    return AcceptedResponse(duplicate=not inserted)


@router.post("/welcome/webhook/", response_model=AcceptedResponse)
async def interface_webhook(
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
) -> AcceptedResponse:
    started = monotonic()
    result = "rejected"
    try:
        if not settings.accept_webhooks:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Webhook ingestion is paused")
        if not _secret_valid(request, settings.interface_webhook_secret):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid secret token")
        async with _webhook_store(session):
            response = await _accept(request, session, settings, source_key="interface", bot_id=None)
        result = "duplicate" if response.duplicate else "accepted"
        return response
    except HTTPException as exc:
        result = "error" if exc.status_code >= 500 else "rejected"
        raise
    except Exception:
        result = "error"
        raise
    finally:
        WEBHOOK_REQUESTS.labels("interface", result).inc()
        WEBHOOK_LATENCY.labels("interface").observe(monotonic() - started)


@router.post("/welcome/view/webhook/", response_model=AcceptedResponse)
async def view_webhook(request: Request, session: SessionDep, settings: SettingsDep) -> AcceptedResponse:
    started = monotonic()
    result = "rejected"
    try:
        if not settings.accept_webhooks or not settings.view_bot_token:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "GramlyView is not configured")
        if not _secret_valid(request, settings.view_webhook_secret):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid secret token")
        async with _webhook_store(session):
            response = await _accept(request, session, settings, source_key="view", bot_id=None)
        result = "duplicate" if response.duplicate else "accepted"
        return response
    except HTTPException as exc:
        result = "error" if exc.status_code >= 500 else "rejected"
        raise
    finally:
        WEBHOOK_REQUESTS.labels("view", result).inc()
        WEBHOOK_LATENCY.labels("view").observe(monotonic() - started)


@router.post("/welcome/client/{public_id}/{path_secret}/", response_model=AcceptedResponse)
async def client_webhook(
    public_id: uuid.UUID,
    path_secret: str,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
) -> AcceptedResponse:
    started = monotonic()
    result = "rejected"
    try:
        if not settings.accept_webhooks:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Webhook ingestion is paused")
        async with _webhook_store(session):
            bot = await find_active_bot(session, public_id)
            if bot is None or not hmac.compare_digest(path_secret, bot.path_secret):
                raise HTTPException(status.HTTP_404_NOT_FOUND)
            if not _secret_valid(request, bot.webhook_secret):
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid secret token")
            response = await _accept(
                request,
                session,
                settings,
                source_key=f"bot:{bot.public_id}",
                bot_id=bot.id,
            )
        result = "duplicate" if response.duplicate else "accepted"
        return response
    except HTTPException as exc:
        result = "error" if exc.status_code >= 500 else "rejected"
        raise
    except Exception:
        result = "error"
        raise
    finally:
        WEBHOOK_REQUESTS.labels("client", result).inc()
        WEBHOOK_LATENCY.labels("client").observe(monotonic() - started)


@router.get("/health/live", include_in_schema=False)
async def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready", include_in_schema=False)
async def ready(session: SessionDep) -> Response:
    try:
        await session.execute(text("SELECT 1"))
    except SQLAlchemyError:
        return Response(status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    return Response(content='{"status":"ok"}', media_type="application/json")
