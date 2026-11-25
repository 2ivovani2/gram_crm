"""Durable Partners payments. Helpers do not commit unless explicitly owning a worker step.

A provider receipt is retained even if its order is unavailable or already paid.
External I/O is never performed under an open financial transaction.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP, Decimal
from itertools import cycle
from random import uniform
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .config import Settings
from .crypto import TokenKeyring
from .crypto_pay import CryptoPay, CryptoPayError, decimal_value, webhook_signature_valid
from .models import (
    IdempotencyRecord,
    InboxEvent,
    LedgerEntry,
    ManagedBot,
    Outbox,
    Owner,
    PayoutRequest,
    Program,
    ProgramAssignment,
    Sale,
)
from .payment_models import FinanceSettings, PaymentDomainEvent, PaymentEvent, PaymentOrder, PaymentReceipt
from .services import split_sale, usd
from .telegram import Telegram, TelegramError

router = APIRouter()
Provider = Literal["telegram_stars", "crypto_pay", "rub_mock"]
CRYPTO_PAY_PAYLOAD_PREFIX = "gramlypartners:"
_LANES = cycle(range(6))


def now() -> datetime:
    return datetime.now(UTC)


def payment_time(value: Any) -> datetime | None:
    try:
        if type(value) is int:
            result = datetime.fromtimestamp(value, UTC)
        elif isinstance(value, str):
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        else:
            return None
        if result.tzinfo is None or result < datetime(2000, 1, 1, tzinfo=UTC) or result > now() + timedelta(minutes=5):
            return None
        return result.astimezone(UTC)
    except (ValueError, OverflowError, OSError):
        return None


def crypto_environment_valid(settings: Settings) -> bool:
    try:
        url = urlsplit(settings.crypto_pay_api_base_url)
        host = "testnet-pay.crypt.bot" if settings.payment_environment == "test" else "pay.crypt.bot"
        return bool(url.scheme == "https" and url.hostname == host and url.port in {None, 443}
                    and not url.username and not url.password and not url.query and not url.fragment
                    and url.path in {"", "/"})
    except ValueError:
        return False


def provider_ready(settings: Settings, provider: str) -> bool:
    if provider == "telegram_stars":
        return (bool(settings.interface_bot_token)
                and settings.telegram_test_environment == (settings.payment_environment == "test"))
    if provider == "crypto_pay":
        return bool(settings.crypto_pay_api_token) and crypto_environment_valid(settings)
    return provider == "rub_mock" and settings.payment_environment == "test"


def enabled(settings: Settings, provider: str) -> bool:
    configured = bool(settings.payment_support_username and settings.payment_terms_url)
    if provider == "telegram_stars":
        return configured and settings.stars_enabled and provider_ready(settings, provider)
    if provider == "crypto_pay":
        return bool(settings.payment_support_username) and settings.crypto_pay_enabled and provider_ready(settings, provider)
    return provider_ready(settings, provider)


def order_json(order: PaymentOrder) -> dict:
    return {"id": order.id, "provider": order.provider, "status": order.status,
            "price_usd": usd(order.price_cents), "original_currency": order.original_currency,
            "original_amount": str(order.expected_amount), "valuation_kind": order.valuation_kind,
            "rate_snapshot": order.rate_snapshot, "is_test": order.is_test,
            "invoice_url": order.invoice_url, "expires_at": order.expires_at.isoformat()}


async def finance_settings_json(session: AsyncSession, settings: Settings) -> dict[str, Any]:
    row = await session.get(FinanceSettings, 1)
    return {"stars_usd_rate": str(row.stars_usd_rate) if row and row.stars_usd_rate else None,
            "revision": row.revision if row else 0, "minimum_payout_usd": "10.00",
            "payment_environment": settings.payment_environment,
            "stars_enabled": enabled(settings, "telegram_stars"),
            "crypto_pay_enabled": enabled(settings, "crypto_pay")}


async def set_finance_settings(session: AsyncSession, stars_usd_rate: str | Decimal, revision: int) -> FinanceSettings:
    try:
        rate = decimal_value(stars_usd_rate)
    except CryptoPayError:
        raise HTTPException(422, "Укажите положительный учётный курс Stars") from None
    if rate >= Decimal("10000000000") or rate != rate.quantize(Decimal("0.0000000001")):
        raise HTTPException(422, "Курс должен быть положительным числом, до 10 знаков после точки")
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('partners:finance-settings', 0))"))
    row = await session.get(FinanceSettings, 1)
    if (row.revision if row else 0) != revision:
        raise HTTPException(409, "Курс изменился; загрузите актуальные настройки")
    if row:
        row.stars_usd_rate, row.revision = rate, row.revision + 1
    else:
        row = FinanceSettings(id=1, stars_usd_rate=rate, revision=1)
        session.add(row)
    await session.flush()
    return row


async def create_order(session: AsyncSession, *, bot_id: int, buyer_telegram_id: int, bundle_id: int,
                       provider: Provider, settings: Settings, idempotency_key: str, buyer_username: str = "",
                       rub_usd_rate: Decimal | None = None) -> PaymentOrder:
    from .content import assigned_bundle
    if not 8 <= len(idempotency_key) <= 128 or any(ord(char) < 32 for char in idempotency_key):
        raise HTTPException(422, "Требуется внутренний ключ идемпотентности заказа")
    scope = f"payment-order:{settings.payment_environment}:{bot_id}:{buyer_telegram_id}"
    fingerprint = hashlib.sha256(json.dumps({"bundle": bundle_id, "provider": provider,
        "rub_usd_rate": str(rub_usd_rate)}, sort_keys=True).encode()).hexdigest()
    await session.execute(text("SET LOCAL lock_timeout = '2s'"))
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                          {"key": scope + ":" + idempotency_key})
    previous = await session.get(IdempotencyRecord, (scope, idempotency_key))
    if previous:
        if previous.request_hash != fingerprint:
            raise HTTPException(409, "Ключ заказа уже использован для другого действия")
        order = await session.get(PaymentOrder, previous.response["order_id"])
        if not order:
            raise HTTPException(409, "Исходный заказ недоступен")
        return order
    if settings.circles_enabled or not enabled(settings, provider) or not 0 < buyer_telegram_id <= 2**63 - 1:
        raise HTTPException(409, "Этот способ оплаты пока недоступен")
    bot = await session.scalar(select(ManagedBot).where(ManagedBot.id == bot_id).with_for_update())
    if not bot or bot.status != "active" or not bot.token_ciphertext:
        raise HTTPException(409, "Бот временно не принимает заказы")
    instance = await session.scalar(select(ProgramAssignment).where(
        ProgramAssignment.bot_id == bot_id, ProgramAssignment.ended_at.is_(None)))
    bundle = await assigned_bundle(session, instance.id, bundle_id) if instance else None
    if not bundle or bundle.price_cents is None or bundle.price_cents <= 0:
        raise HTTPException(409, "Комплект сейчас недоступен для покупки")
    program = await session.get(Program, bot.program_id)
    rate_snapshot: dict[str, Any] = {}
    amount, currency = Decimal(bundle.price_cents) / 100, "USD"
    valuation = "test" if settings.payment_environment == "test" else "actual_usd"
    if provider == "telegram_stars":
        finance = await session.get(FinanceSettings, 1)
        if not finance or not finance.stars_usd_rate:
            raise HTTPException(409, "Курс Stars пока не настроен")
        rate = finance.stars_usd_rate
        amount = (amount / rate).to_integral_value(rounding=ROUND_CEILING)
        currency = "XTR"
        valuation = "stars_estimate"
        rate_snapshot = {"net_usd_per_star": str(rate), "stars": int(amount)}
    elif provider == "rub_mock":
        if rub_usd_rate is None or not rub_usd_rate.is_finite() or rub_usd_rate <= 0:
            raise HTTPException(422, "Для тестового RUB счёта требуется явный курс")
        amount = (amount * rub_usd_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        currency, rate_snapshot = "RUB", {"usd_rub_rate": str(rub_usd_rate)}
    if amount <= 0 or amount >= Decimal("1000000000000000000"):
        raise HTTPException(422, "Сумма счёта выходит за допустимый диапазон")
    order = PaymentOrder(owner_id=bot.owner_id, bot_id=bot.id, instance_id=instance.id,
        program_id=program.id, program_name=program.name, bundle_id=bundle.id,
        publication_version=bundle.publication_version, bundle_title=bundle.title,
        buyer_telegram_id=buyer_telegram_id, buyer_username=buyer_username[:64],
        provider=provider, is_test=settings.payment_environment == "test", price_cents=bundle.price_cents,
        owner_share_bps=program.owner_share_bps, original_currency=currency, expected_amount=amount,
        valuation_kind=valuation, rate_snapshot=rate_snapshot,
        expires_at=now() + timedelta(seconds=settings.payment_invoice_ttl_seconds))
    session.add(order)
    await session.flush()
    session.add(IdempotencyRecord(scope=scope, key=idempotency_key, request_hash=fingerprint,
                                  response={"order_id": order.id}))
    await session.flush()
    return order


def enqueue(session, keyring, bot_id: int | None, buyer: int, method: str, payload: dict,
            *, interface_bot_id: int | None = None) -> None:
    session.add(Outbox(bot_id=bot_id, interface_bot_id=interface_bot_id, chat_id=buyer, method=method,
                       circles_notice="_circles_notice" in payload,
                       payload_ciphertext=keyring.encrypt(json.dumps(payload))))


async def _checkout_valid(session, order: PaymentOrder | None, buyer: int, bot_id: int | None) -> bool:
    from .content import assigned_bundle
    if not order or (bot_id is not None and order.bot_id != bot_id) or order.buyer_telegram_id != buyer:
        return False
    if order.status not in {"queued", "pending", "creating", "invoice_unknown"} or order.expires_at <= now():
        return False
    bot = await session.get(ManagedBot, order.bot_id)
    if not bot or bot.status != "active":
        return False
    bundle = await assigned_bundle(session, order.instance_id, order.bundle_id)
    return bool(bundle and bundle.publication_version == order.publication_version)


def _invoice_markup(url: str, label: str = "Оплатить") -> dict:
    from .bot import ICONS
    return {"inline_keyboard": [[{"text": label, "url": url,
                                  "icon_custom_emoji_id": ICONS["cabinet"], "style": "primary"}]]}


async def process_callback(session: AsyncSession, settings: Settings, keyring: TokenKeyring,
                           event: InboxEvent, update: dict[str, Any]) -> bool:
    callback = update.get("callback_query") or {}
    data = callback.get("data", "")
    if not isinstance(data, str) or not data.startswith("pay:"):
        return False
    buyer = (callback.get("from") or {}).get("id")
    order = await session.get(PaymentOrder, data[4:])
    valid = await _checkout_valid(session, order, buyer, event.bot_id)
    text_value = "Счёт готовится. Попробуйте ещё раз." if valid else "Заказ недоступен."
    enqueue(session, keyring, event.bot_id, buyer, "answerCallbackQuery",
            {"callback_query_id": callback.get("id"), "text": text_value})
    if valid and order.invoice_url:
        enqueue(session, keyring, event.bot_id, buyer, "sendMessage", {"chat_id": buyer,
            "text": "Оплатите заказ по защищённой ссылке.",
            "reply_markup": _invoice_markup(order.invoice_url)})
    return True


async def _receipt(session, keyring, *, provider: str, reference: str, kind: str,
                   order: PaymentOrder | None, bot_id: int | None, buyer: int | None,
                   currency: str, amount: str, raw: dict, is_test: bool) -> tuple[PaymentReceipt, bool]:
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                          {"key": f"partners:receipt:{provider}:{is_test}:{reference}:{kind}"})
    old = await session.scalar(select(PaymentReceipt).where(PaymentReceipt.provider == provider,
        PaymentReceipt.reference == reference, PaymentReceipt.kind == kind, PaymentReceipt.is_test.is_(is_test)))
    if old:
        return old, False
    receipt = PaymentReceipt(provider=provider, reference=reference, kind=kind,
        order_id=order.id if order else None, bot_id=bot_id, buyer_telegram_id=buyer,
        original_currency=currency[:8], original_amount=amount[:64],
        payload_ciphertext=keyring.encrypt(json.dumps(raw)), is_test=is_test)
    session.add(receipt)
    await session.flush()
    return receipt, True


async def _refund(session, order: PaymentOrder, receipt: PaymentReceipt) -> None:
    await session.scalar(select(Owner).where(Owner.id == order.owner_id).with_for_update())
    sale = await session.scalar(select(Sale).where(Sale.order_id == order.id).with_for_update())
    if not sale:
        receipt.status = "pending_payment"
        return
    if sale.provider_reference != f"{receipt.provider}:{'test' if receipt.is_test else 'live'}:{receipt.reference}":
        receipt.status = "excess_refunded"
        return
    if sale.status != "refunded":
        session.add(LedgerEntry(owner_id=sale.owner_id, sale_id=sale.id, kind="refund",
            amount_cents=-sale.owner_cents, is_test=sale.is_test, valuation_kind=sale.valuation_kind))
        sale.status, order.status = "refunded", "refunded"
        session.add(PaymentDomainEvent(order_id=order.id, sale_id=sale.id, kind="purchase_refunded"))
    order.lease_token = order.lease_until = None
    receipt.status = "refunded"


async def _settle(session, order: PaymentOrder, receipt: PaymentReceipt, *, gross: int,
                  fee: int | None, rate_snapshot: dict | None = None, paid_at: datetime | None = None) -> None:
    # Locking the order serializes distinct charges as well as webhook retries.
    existing = await session.scalar(select(Sale).where(Sale.order_id == order.id))
    if existing:
        receipt.status = "overpayment"
        return
    await session.scalar(select(Owner).where(Owner.id == order.owner_id).with_for_update())
    owner, platform = split_sale(gross, fee or 0, order.owner_share_bps)
    sale = Sale(provider_reference=f"{receipt.provider}:{'test' if receipt.is_test else 'live'}:{receipt.reference}", order_id=order.id,
        owner_id=order.owner_id, bot_id=order.bot_id, program_id=order.program_id,
        program_name=order.program_name, owner_share_bps=order.owner_share_bps,
        buyer_telegram_id=order.buyer_telegram_id, buyer_username=order.buyer_username,
        instance_id=order.instance_id, bundle_id=order.bundle_id, publication_version=order.publication_version,
        provider=order.provider, original_currency=receipt.original_currency,
        original_amount=receipt.original_amount, valuation_kind=order.valuation_kind,
        rate_snapshot=rate_snapshot or order.rate_snapshot, gross_cents=gross, fee_cents=fee,
        owner_cents=owner, platform_cents=platform, is_test=order.is_test, created_at=paid_at or now())
    session.add(sale)
    await session.flush()
    session.add(LedgerEntry(owner_id=order.owner_id, sale_id=sale.id, kind="commission", amount_cents=owner,
                            is_test=order.is_test, valuation_kind=order.valuation_kind))
    session.add(PaymentDomainEvent(order_id=order.id, sale_id=sale.id))
    order.status, receipt.status = "paid", "credited"
    order.lease_token = order.lease_until = None
    early_refund = await session.scalar(select(PaymentReceipt).where(
        PaymentReceipt.provider == receipt.provider, PaymentReceipt.reference == receipt.reference,
        PaymentReceipt.kind == "refund", PaymentReceipt.status == "pending_payment",
        PaymentReceipt.is_test.is_(receipt.is_test)))
    if early_refund:
        await _refund(session, order, early_refund)


async def process_update(session: AsyncSession, settings: Settings, keyring: TokenKeyring,
                         update: dict[str, Any], *, bot_id: int | None = None,
                         ingress_is_test: bool | None = None) -> bool:
    # Explicit mode comes from the durable, authenticated ingress envelope. Current settings must
    # not relabel an older queued receipt after a deployment switches provider environments.
    supplied_ingress = ingress_is_test is not None
    if ingress_is_test is None:
        ingress_is_test = settings.payment_environment == "test"
    transport_matches = supplied_ingress or settings.telegram_test_environment == ingress_is_test
    query = update.get("pre_checkout_query")
    if isinstance(query, dict):
        buyer = (query.get("from") or {}).get("id")
        order = await session.get(PaymentOrder, str(query.get("invoice_payload", "")))
        valid = (await _checkout_valid(session, order, buyer, bot_id)
            and bot_id is None and order.provider == "telegram_stars" and enabled(settings, "telegram_stars")
            and transport_matches and order.is_test == ingress_is_test
            and ingress_is_test == (settings.payment_environment == "test")
            and query.get("currency") == "XTR" and type(query.get("total_amount")) is int
            and query["total_amount"] == order.expected_amount)
        payload = {"pre_checkout_query_id": query.get("id"), "ok": bool(valid)}
        if not valid:
            payload["error_message"] = "Заказ недоступен. Вернитесь к выбору комплекта."
        enqueue(session, keyring, bot_id, buyer, "answerPreCheckoutQuery", payload)
        return True
    message = update.get("message") or {}
    raw, kind = message.get("successful_payment"), "payment"
    if not isinstance(raw, dict):
        raw, kind = message.get("refunded_payment"), "refund"
    if not isinstance(raw, dict):
        return False
    buyer = (message.get("from") or {}).get("id")
    charge = raw.get("telegram_payment_charge_id")
    if not isinstance(charge, str) or not charge:
        raise ValueError("payment_charge_invalid")
    reference = f"{bot_id or 0}:" + hashlib.sha256(charge.encode()).hexdigest()
    order = await session.scalar(select(PaymentOrder).where(PaymentOrder.id == str(raw.get("invoice_payload", "")))
                                 .with_for_update())
    receipt, fresh = await _receipt(session, keyring, provider="telegram_stars", reference=reference,
        kind=kind, order=order, bot_id=bot_id, buyer=buyer, currency=str(raw.get("currency", "")),
        amount=str(raw.get("total_amount", "")), raw=raw,
        is_test=ingress_is_test)
    if not fresh:
        return True
    valid = (order and order.provider == "telegram_stars" and bot_id is None
        and transport_matches and order.is_test == ingress_is_test
        and order.buyer_telegram_id == buyer and raw.get("currency") == "XTR"
        and type(raw.get("total_amount")) is int and raw["total_amount"] == order.expected_amount)
    if not valid:
        receipt.status = "unmatched"
    elif kind == "refund":
        await _refund(session, order, receipt)
    else:
        gross = int((order.expected_amount * Decimal(order.rate_snapshot["net_usd_per_star"]) * 100)
                    .quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        await _settle(session, order, receipt, gross=gross, fee=None, paid_at=payment_time(message.get("date")))
    return True


async def confirm_mock_order(session: AsyncSession, keyring: TokenKeyring, order_id: str) -> PaymentOrder:
    """Server/admin test adapter only. Never called from a buyer callback."""
    order = await session.scalar(select(PaymentOrder).where(PaymentOrder.id == order_id).with_for_update())
    if not order or order.provider != "rub_mock" or not order.is_test:
        raise HTTPException(409, "Это не тестовый RUB заказ")
    receipt, fresh = await _receipt(session, keyring, provider="rub_mock", reference=order.id,
        kind="payment", order=order, bot_id=order.bot_id, buyer=order.buyer_telegram_id,
        currency="RUB", amount=str(order.expected_amount), raw={"test": True}, is_test=True)
    if fresh:
        await _settle(session, order, receipt, gross=order.price_cents, fee=0)
    return order


@router.post("/webhooks/payments/crypto")
async def crypto_webhook(request: Request) -> dict:
    settings = request.app.state.settings
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > settings.max_webhook_body_bytes:
            raise HTTPException(413, "Слишком большое событие")
    if not webhook_signature_valid(settings.crypto_pay_api_token, bytes(raw), request.headers.get(
            "Crypto-Pay-API-Signature", "")):
        raise HTTPException(403, "Нет доступа")
    try:
        body = json.loads(raw)
        invoice_id = body["payload"]["invoice_id"]
        if body.get("update_type") != "invoice_paid" or type(invoice_id) is not int or invoice_id <= 0:
            raise ValueError
        keyring = TokenKeyring.parse(settings.token_encryption_keys)
        async with asyncio.timeout(2.5), request.app.state.sessions() as session:
            await session.execute(text("SET LOCAL statement_timeout = '2s'"))
            await session.execute(insert(PaymentEvent).values(provider="crypto_pay",
                event_key=f"invoice_paid:{invoice_id}", provider_reference=str(invoice_id),
                payload_ciphertext=keyring.encrypt(bytes(raw).decode()),
                is_test=settings.payment_environment == "test").on_conflict_do_nothing())
            await session.commit()
    except (KeyError, TypeError, ValueError, RecursionError):
        raise HTTPException(400, "Некорректное событие") from None
    except (SQLAlchemyError, TimeoutError):
        raise HTTPException(503, "Событие пока не сохранено; повторите доставку") from None
    return {"ok": True}


async def verify_crypto(session, keyring, raw: dict, *, is_test: bool, fee_rate: Decimal | None = None, settings=None) -> None:
    from .circles_payments import PREFIX, settle

    identifier = str(raw.get("invoice_id", ""))
    payload = raw.get("payload")
    if isinstance(payload, str) and payload.startswith(PREFIX):
        await settle(session, keyring, raw, is_test=is_test, settings=settings)
        return
    order_id = payload.removeprefix(CRYPTO_PAY_PAYLOAD_PREFIX) if isinstance(payload, str) else ""
    order = await session.scalar(select(PaymentOrder).where(PaymentOrder.id == order_id)
                                 .with_for_update())
    receipt, fresh = await _receipt(session, keyring, provider="crypto_pay", reference=identifier,
        kind="payment", order=order, bot_id=order.bot_id if order else None,
        buyer=order.buyer_telegram_id if order else None, currency=str(raw.get("fiat", "")),
        amount=str(raw.get("amount", "")), raw=raw, is_test=is_test)
    if not fresh and receipt.status in {"credited", "overpayment"}:
        return
    if (not order or order.provider != "crypto_pay" or order.is_test != is_test
            or raw.get("status") != "paid" or raw.get("currency_type") != "fiat"
            or raw.get("fiat") != "USD" or decimal_value(raw.get("amount")) != order.expected_amount
            or order.provider_invoice_id not in {None, identifier} or raw.get("paid_asset") not in {"USDT", "TON"}):
        receipt.status = "unmatched"
        return
    if raw.get("fee_asset") not in {"USDT", "TON"} or raw.get("fee_amount") is None:
        receipt.status = "fee_pending"
        raise CryptoPayError("crypto_pay_fee_unavailable")
    rate = decimal_value(raw.get("paid_usd_rate", raw.get("paid_fiat_rate")))
    fee_rate = rate if raw["fee_asset"] == raw["paid_asset"] else fee_rate
    if fee_rate is None:
        raise CryptoPayError("crypto_pay_fee_rate_unavailable")
    fee_amount = decimal_value(raw["fee_amount"], zero=True)
    fee = int((fee_amount * fee_rate * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    snapshot = {"paid_asset": raw["paid_asset"], "paid_amount": str(decimal_value(raw.get("paid_amount"))),
        "paid_usd_rate": str(rate), "fee_asset": raw["fee_asset"], "fee_amount": str(fee_amount),
        "fee_usd_rate": str(fee_rate)}
    order.provider_invoice_id = identifier
    await _settle(session, order, receipt, gross=order.price_cents, fee=fee, rate_snapshot=snapshot,
                  paid_at=payment_time(raw.get("paid_at")))


async def _claim(sessions, model, statuses: tuple[str, ...], *filters):
    async with sessions() as session:
        row = await session.scalar(select(model).where(*filters, model.status.in_(statuses), model.due_at <= now(),
            or_(model.lease_until.is_(None), model.lease_until <= now()))
            .order_by(model.due_at, model.id).limit(1).with_for_update(skip_locked=True))
        if not row:
            return None
        row.lease_token, row.lease_until = uuid4().hex, now() + timedelta(seconds=60)
        row.attempts += 1
        if model is PayoutRequest and row.status == "approved":
            row.status = "processing"
        await session.commit()
        return row


async def _defer(sessions, model, row, code: str, seconds: int = 30):
    async with sessions() as session:
        current = await session.scalar(select(model).where(model.id == row.id,
            model.lease_token == row.lease_token).with_for_update())
        if current:
            current.lease_token = current.lease_until = None
            if model is PayoutRequest and current.status == "processing":
                current.status = "approved"  # No transfer can precede the committed unknown state.
            base = min(1800, seconds * 2 ** min(max(row.attempts - 1, 0), 6))
            delay = min(1800, base + uniform(0, base * 0.2))
            current.last_error_code, current.due_at = code, now() + timedelta(seconds=delay)
            if row.attempts >= 8:
                from .content import notify
                await notify(session, f"payment:{model.__tablename__}:{row.id}:needs_attention",
                    "financial_payment_attention", "Платёж или выплата требуют проверки; безопасная сверка продолжается.",
                    {"resource": model.__tablename__, "resource_id": str(row.id), "error_code": code,
                     "attempts": row.attempts, "is_test": row.is_test})
            await session.commit()


async def _crypto_event_step(sessions, settings, crypto, keyring) -> bool:
    event = await _claim(sessions, PaymentEvent, ("pending",))
    if not event:
        return False
    if event.is_test != (settings.payment_environment == "test") or not crypto_environment_valid(settings):
        await _defer(sessions, PaymentEvent, event, "payment_environment_changed", 300)
        return True
    try:
        invoices = await crypto.invoices(invoice_id=event.provider_reference)
        if len(invoices) != 1 or str(invoices[0].get("invoice_id")) != event.provider_reference:
            raise CryptoPayError("crypto_pay_invoice_missing")
        raw = invoices[0]
        from .circles_payments import PREFIX

        fee_rate = (await crypto.rate(str(raw["fee_asset"]))
                    if not str(raw.get("payload", "")).startswith(PREFIX)
                    and raw.get("fee_asset") in {"USDT", "TON"} and raw.get("fee_asset") != raw.get("paid_asset")
                    else None)
        async with sessions() as session:
            current = await session.scalar(select(PaymentEvent).where(PaymentEvent.id == event.id,
                PaymentEvent.lease_token == event.lease_token).with_for_update())
            if current:
                await verify_crypto(session, keyring, raw, is_test=event.is_test, fee_rate=fee_rate, settings=settings)
                current.status, current.payload_ciphertext = "done", ""
                current.lease_token = current.lease_until = None
                await session.commit()
    except (CryptoPayError, KeyError, ValueError) as exc:
        await _defer(sessions, PaymentEvent, event, getattr(exc, "code", "crypto_pay_invalid_invoice"))
    return True


async def _invoice_step(sessions, settings, telegram, crypto, keyring) -> bool:
    order = await _claim(sessions, PaymentOrder, ("queued", "creating", "invoice_unknown", "pending"))
    if not order:
        return False
    if (order.is_test != (settings.payment_environment == "test") or not provider_ready(settings, order.provider)
            or (order.status == "queued" and not enabled(settings, order.provider))):
        await _defer(sessions, PaymentOrder, order, "provider_disabled", 300)
        return True
    try:
        token = settings.interface_bot_token
        if order.provider == "rub_mock":
            await _defer(sessions, PaymentOrder, order, "mock_server_confirmation_required", 300)
            return True
        if order.status == "queued":
            # Crash or timeout after this commit must reconcile, never blindly create a second invoice.
            async with sessions() as session:
                current = await session.get(PaymentOrder, order.id)
                if current.lease_token != order.lease_token:
                    return True
                if not await _checkout_valid(session, current, current.buyer_telegram_id, current.bot_id):
                    current.status = "cancelled"
                    current.lease_token = current.lease_until = None
                    await session.commit()
                    return True
                current.status = "creating"
                await session.commit()
            if order.provider == "telegram_stars":
                if not token:
                    raise CryptoPayError("bot_token_unavailable")
                url = await telegram.call(token, "createInvoiceLink", {"title": order.bundle_title[:32],
                    "description": order.bundle_title[:255], "payload": order.id, "provider_token": "",
                    "currency": "XTR", "prices": [{"label": order.bundle_title[:32], "amount": int(order.expected_amount)}]})
                if not isinstance(url, str) or not url.startswith("https://t.me/"):
                    raise CryptoPayError("telegram_invoice_invalid")
                raw = None
            else:
                raw = await crypto.create_invoice(usd(order.price_cents), CRYPTO_PAY_PAYLOAD_PREFIX + order.id, order.bundle_title,
                                                  settings.payment_invoice_ttl_seconds)
                url = raw.get("bot_invoice_url")
                if not isinstance(url, str) or not url.startswith("https://t.me/"):
                    raise CryptoPayError("crypto_pay_invoice_url_invalid")
            async with sessions() as session:
                current = await session.scalar(select(PaymentOrder).where(PaymentOrder.id == order.id,
                    PaymentOrder.lease_token == order.lease_token).with_for_update())
                if current:
                    current.invoice_url, current.status = url, "pending"
                    current.provider_invoice_id = str(raw["invoice_id"]) if raw else None
                    current.lease_token = current.lease_until = None
                    current.due_at = now() + timedelta(seconds=settings.payment_poll_seconds)
                    enqueue(session, keyring, order.bot_id, order.buyer_telegram_id, "sendMessage", {
                        "chat_id": order.buyer_telegram_id, "text": "Счёт готов. Оплатите заказ по ссылке.",
                        "reply_markup": _invoice_markup(url)})
                    await session.commit()
        elif order.provider == "crypto_pay":
            invoices = await crypto.invoices(invoice_id=order.provider_invoice_id, offset=order.reconcile_offset)
            match = next((x for x in invoices if x.get("payload") in (order.id, CRYPTO_PAY_PAYLOAD_PREFIX + order.id)), None)
            fee_rate = (await crypto.rate(str(match["fee_asset"])) if match and match.get("status") == "paid"
                and match.get("fee_asset") in {"USDT", "TON"} and match.get("fee_asset") != match.get("paid_asset") else None)
            async with sessions() as session:
                current = await session.scalar(select(PaymentOrder).where(PaymentOrder.id == order.id,
                    PaymentOrder.lease_token == order.lease_token).with_for_update())
                if current:
                    if match:
                        recovered_url = match.get("bot_invoice_url")
                        if recovered_url is not None and (not isinstance(recovered_url, str) or not recovered_url.startswith("https://t.me/")):
                            raise CryptoPayError("crypto_pay_invoice_url_invalid")
                        if not current.invoice_url and recovered_url and match.get("status") == "active":
                            enqueue(session, keyring, current.bot_id, current.buyer_telegram_id, "sendMessage", {
                                "chat_id": current.buyer_telegram_id, "text": "Счёт готов. Оплатите заказ по ссылке.",
                                "reply_markup": _invoice_markup(recovered_url)})
                        current.provider_invoice_id, current.invoice_url = str(match["invoice_id"]), recovered_url
                        current.status = "expired" if match.get("status") == "expired" else "pending"
                        if match.get("status") == "paid":
                            await verify_crypto(session, keyring, match, is_test=current.is_test, fee_rate=fee_rate, settings=settings)
                    else:
                        current.status = "invoice_unknown"
                        current.reconcile_offset = order.reconcile_offset + 100 if len(invoices) == 100 else 0
                    current.lease_token = current.lease_until = None
                    current.due_at = now() + timedelta(seconds=settings.payment_poll_seconds)
                    await session.commit()
        else:
            if not token:
                raise CryptoPayError("bot_token_unavailable")
            result = await telegram.call(token, "getStarTransactions", {"offset": order.reconcile_offset, "limit": 100})
            transactions = result.get("transactions") if isinstance(result, dict) else None
            if not isinstance(transactions, list) or any(not isinstance(tx, dict) for tx in transactions):
                raise TelegramError("telegram_transactions_invalid")
            async with sessions() as session:
                current = await session.scalar(select(PaymentOrder).where(PaymentOrder.id == order.id,
                    PaymentOrder.lease_token == order.lease_token).with_for_update())
                if current:
                    for tx in transactions:
                        source = tx.get("source") or {}
                        if (source.get("transaction_type") == "invoice_payment" and source.get("invoice_payload") == order.id
                                and (source.get("user") or {}).get("id") == order.buyer_telegram_id
                                and tx.get("amount") == order.expected_amount and not tx.get("nanostar_amount")):
                            await process_update(session, settings, keyring, {"message": {
                                "from": {"id": order.buyer_telegram_id}, "date": tx.get("date"), "successful_payment": {
                                    "currency": "XTR", "total_amount": tx["amount"], "invoice_payload": order.id,
                                    "telegram_payment_charge_id": tx["id"]}}}, bot_id=None)
                    current.reconcile_offset = order.reconcile_offset + 100 if len(transactions) == 100 else 0
                    current.lease_token = current.lease_until = None
                    current.due_at = now() + timedelta(seconds=settings.payment_poll_seconds)
                    full_scan = len(transactions) < 100
                    if current.status in {"pending", "creating", "invoice_unknown"} and current.expires_at <= now() and full_scan:
                        # Dormant only after ALL pages were checked. A late authenticated receipt can
                        # still settle this snapshot; expired orders are excluded from periodic polling.
                        current.status = "expired"
                    elif current.status in {"creating", "invoice_unknown"} and not current.invoice_url:
                        # Link creation alone cannot charge the buyer. Once a full history pass found no
                        # receipt, issue a replacement URL with the SAME immutable order payload.
                        current.status = "queued" if full_scan else "invoice_unknown"
                        current.last_error_code = "stars_invoice_unknown"
                    await session.commit()
    except (CryptoPayError, TelegramError, ValueError) as exc:
        await _defer(sessions, PaymentOrder, order, getattr(exc, "code", "invoice_invalid"))
    return True


async def _stars_receipt_step(sessions, settings, telegram, keyring) -> bool:
    receipt = await _claim(sessions, PaymentReceipt, ("overpayment", "refund_requested", "refund_unknown"))
    if not receipt:
        return False
    if (receipt.provider != "telegram_stars" or not provider_ready(settings, "telegram_stars")
            or receipt.is_test != (settings.payment_environment == "test")):
        await _defer(sessions, PaymentReceipt, receipt, "manual_provider_refund_required", 300)
        return True
    try:
        token = settings.interface_bot_token
        if not token:
            raise CryptoPayError("refund_bot_token_unavailable")
        charge = json.loads(keyring.decrypt(receipt.payload_ciphertext))["telegram_payment_charge_id"]
        if receipt.status != "refund_unknown":
            async with sessions() as session:
                current = await session.scalar(select(PaymentReceipt).where(PaymentReceipt.id == receipt.id,
                    PaymentReceipt.lease_token == receipt.lease_token).with_for_update())
                if not current:
                    return True
                current.status = "refund_unknown"
                await session.commit()
            confirmed = await telegram.call(token, "refundStarPayment", {
                "user_id": receipt.buyer_telegram_id, "telegram_payment_charge_id": charge}) is True
            if not confirmed:
                raise TelegramError("refund_unconfirmed", retry_after=300)
        else:
            result = await telegram.call(token, "getStarTransactions", {"offset": receipt.reconcile_offset, "limit": 100})
            transactions = result.get("transactions") if isinstance(result, dict) else None
            if not isinstance(transactions, list) or any(not isinstance(tx, dict) for tx in transactions):
                raise TelegramError("telegram_transactions_invalid")
            confirmed = any(isinstance(tx, dict) and tx.get("id") == charge and
                (tx.get("receiver") or {}).get("user", {}).get("id") == receipt.buyer_telegram_id and
                abs(tx.get("amount", 0)) == Decimal(receipt.original_amount) for tx in transactions)
        delay = 300
        async with sessions() as session:
            current = await session.scalar(select(PaymentReceipt).where(PaymentReceipt.id == receipt.id,
                PaymentReceipt.lease_token == receipt.lease_token).with_for_update())
            if current:
                if confirmed:
                    current.last_error_code = None
                    order = await session.scalar(select(PaymentOrder).where(PaymentOrder.id == receipt.order_id).with_for_update())
                    # Only the originally credited charge can reverse the sale. An excess charge has no ledger credit.
                    sale = await session.scalar(select(Sale).where(Sale.order_id == receipt.order_id))
                    if order and sale and sale.provider_reference == f"telegram_stars:{'test' if receipt.is_test else 'live'}:{receipt.reference}":
                        await _refund(session, order, current)
                    else:
                        current.status = "excess_refunded"
                else:
                    current.reconcile_offset = receipt.reconcile_offset + 100 if len(transactions) == 100 else 0
                    if len(transactions) < 100:
                        from .content import notify
                        delay = 1800
                        current.last_error_code = "refund_unconfirmed"
                        await notify(session, f"payment:{PaymentReceipt.__tablename__}:{receipt.id}:needs_attention",
                            "financial_payment_attention",
                            "Возврат Stars не подтверждён после полной сверки. Проверьте возврат у провайдера; безопасная сверка продолжается.",
                            {"resource": PaymentReceipt.__tablename__, "resource_id": str(receipt.id),
                             "error_code": current.last_error_code, "attempts": receipt.attempts,
                             "is_test": receipt.is_test})
                current.lease_token = current.lease_until = None
                current.due_at = now() + timedelta(seconds=delay)
                await session.commit()
    except (TelegramError, CryptoPayError, ValueError) as exc:
        await _defer(sessions, PaymentReceipt, receipt, getattr(exc, "code", "refund_unconfirmed"), 300)
    return True


def transfer_matches(transfer: dict, payout: PayoutRequest) -> bool:
    return (transfer.get("status") == "completed" and transfer.get("spend_id") == payout.spend_id
        and type(transfer.get("user_id")) in {str, int}
        and str(transfer["user_id"]) == str(payout.recipient_telegram_id)
        and transfer.get("asset") == "USDT"
        and decimal_value(transfer.get("amount")) == Decimal(payout.asset_amount or "0")
        and bool(transfer.get("transfer_id")))


async def _payout_step(sessions, settings, crypto) -> bool:
    payout = await _claim(sessions, PayoutRequest, ("approved", "processing", "unknown"))
    if not payout:
        return False
    if payout.is_test or settings.payment_environment != "live" or not provider_ready(settings, "crypto_pay"):
        await _defer(sessions, PayoutRequest, payout, "payout_provider_disabled", 300)
        return True
    try:
        transfer = await crypto.get_transfer(payout.spend_id)
        if transfer is None:
            if not enabled(settings, "crypto_pay"):
                raise CryptoPayError("payout_new_transfers_disabled")
            if not payout.asset_amount:
                rate = await crypto.rate("USDT")
                amount = (Decimal(payout.amount_cents) / 100 / rate).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
                async with sessions() as session:
                    current = await session.scalar(select(PayoutRequest).where(PayoutRequest.id == payout.id,
                        PayoutRequest.lease_token == payout.lease_token).with_for_update())
                    if not current:
                        return True
                    current.asset_amount, current.rate_snapshot = str(amount), {"usdt_usd_rate": str(rate)}
                    await session.commit()
                payout.asset_amount = str(amount)
            if await crypto.balance() < Decimal(payout.asset_amount):
                raise CryptoPayError("payout_insufficient_usdt")
            async with sessions() as session:
                current = await session.scalar(select(PayoutRequest).where(PayoutRequest.id == payout.id,
                    PayoutRequest.lease_token == payout.lease_token).with_for_update())
                if not current:
                    return True
                current.status = "unknown"
                await session.commit()
            await crypto.transfer(payout.recipient_telegram_id, payout.asset_amount, payout.spend_id)
            transfer = await crypto.get_transfer(payout.spend_id)
        if not transfer or not transfer_matches(transfer, payout):
            raise CryptoPayError("payout_transfer_unconfirmed")
        async with sessions() as session:
            await session.scalar(select(Owner).where(Owner.id == payout.owner_id).with_for_update())
            current = await session.scalar(select(PayoutRequest).where(PayoutRequest.id == payout.id,
                PayoutRequest.lease_token == payout.lease_token).with_for_update())
            if current:
                current.status, current.provider_transfer_id = "paid", str(transfer["transfer_id"])
                current.lease_token = current.lease_until = None
                session.add_all([LedgerEntry(owner_id=current.owner_id, payout_id=current.id,
                    kind="reserve_release", amount_cents=current.amount_cents, is_test=False, valuation_kind="actual_usd"),
                    LedgerEntry(owner_id=current.owner_id, payout_id=current.id, kind="payout",
                    amount_cents=-current.amount_cents, is_test=False, valuation_kind="actual_usd")])
                await session.commit()
    except (CryptoPayError, ValueError) as exc:
        await _defer(sessions, PayoutRequest, payout, getattr(exc, "code", "payout_transfer_invalid"), 300)
    return True


async def tick(sessions: async_sessionmaker[AsyncSession], settings: Settings,
               telegram: Telegram, keyring: TokenKeyring, *, client: httpx.AsyncClient | None = None) -> bool:
    async with (nullcontext(client) if client is not None else httpx.AsyncClient()) as client:
        crypto = CryptoPay(client, settings.crypto_pay_api_token, settings.crypto_pay_api_base_url)
        # Rotate bounded work classes without letting a continuously replenished invoice lane starve payouts.
        from .circles_payments import stars_invoice_step
        from .circles_payments import step as circles_step

        lane = next(_LANES)
        steps = [lambda: _crypto_event_step(sessions, settings, crypto, keyring),
                 lambda: _payout_step(sessions, settings, crypto),
                 lambda: _invoice_step(sessions, settings, telegram, crypto, keyring),
                 lambda: _stars_receipt_step(sessions, settings, telegram, keyring),
                 lambda: circles_step(sessions, settings, crypto, keyring),
                 lambda: stars_invoice_step(sessions, settings, telegram, keyring)]
        for offset in range(len(steps)):
            if await steps[(lane + offset) % len(steps)]():
                return True
    return False
