"""Hosted payments use Hello's existing subscription and USDT-wallet journals."""
import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from gramly_gateways import GatewayError, minor
from gramly_gateways.runtime import available, enqueue, step
from gramly_gateways.webhooks import admit, body, relay
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .crypto_pay import CryptoPayClient
from .db import independent_session
from .gateway_models import GatewayCheckout, GatewaySignal
from .models import Payment, WalletOperation

router = APIRouter()


@router.post("/api/v1/payments/cispay/webhook")
async def webhook(request: Request) -> dict[str, bool]:
    try:
        raw = await body(request)
        async with independent_session() as session, session.begin():
            await admit(session, GatewayCheckout, GatewaySignal, get_settings(), raw,
                        request.headers.get("X-Signature", ""))
    except GatewayError:
        raise HTTPException(403, "Invalid payment notification") from None
    return {"accepted": True}


async def quote_currency(amount: Decimal, currency: str, client: CryptoPayClient, *, from_usdt: bool = False) -> int:
    if from_usdt:
        rate = await client.exchange_rate("USDT", currency)
        if not rate.is_finite() or rate <= 0:
            raise GatewayError("exchange_rate_unavailable")
        converted = amount * rate
    elif currency == "USD":
        rub = await client.exchange_rate("USDT", "RUB")
        usd = await client.exchange_rate("USDT", "USD")
        if not rub.is_finite() or rub <= 0 or not usd.is_finite() or usd <= 0:
            raise GatewayError("exchange_rate_unavailable")
        converted = amount * usd / rub
    else:
        converted = amount
    return minor(converted.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


async def create(owner_id: int, method: str, *, key: str, months: int = 1, offer: str = "business", top_up: str | None = None) -> Any:
    from .billing import business_plan
    from .billing_offers import business_quote
    from .commercial import payment_method_ready
    from .finance import create_payment
    from .private_subscriptions import private_manager
    from .wallet import account, money
    settings = get_settings()
    if not available(settings, method):
        raise GatewayError("method_unavailable")
    client = CryptoPayClient(settings.crypto_pay_api_token, settings.crypto_pay_api_base_url)
    currency = "RUB" if method in {"sbp", "card"} else "USD"
    intent = {"offer": offer, "months": months, "top_up": str(money(top_up, top_up=True)) if top_up is not None else None}
    async with independent_session() as session:
        old = await session.scalar(select(GatewayCheckout).where(GatewayCheckout.idempotency_key == key))
        if old:
            if old.payer_id != owner_id or old.method != method or old.snapshot.get("request") != intent:
                raise GatewayError("idempotency_mismatch")
            return old
        if top_up is None:
            plan = await business_plan(session)
            if not payment_method_ready(plan, "crypto_pay"):
                raise GatewayError("price_unconfigured")
            snapshot = business_quote(plan, months)
            plan_id = plan.id
            manager = await private_manager(session) if offer == "private_weekly" else None
            if offer == "private_weekly" and (manager is None or months != 1):
                raise GatewayError("private_offer_unavailable")
            if offer not in {"business", "private_weekly"}:
                raise GatewayError("unknown_offer")
        else:
            value = money(top_up, top_up=True)
            snapshot = {"wallet_usdt": str(value)}
    # Rate requests never hold a database connection or a financial row lock.
    if top_up is not None:
        amount = await quote_currency(value, currency, client, from_usdt=True)
    elif offer == "private_weekly":
        usd_rate = await client.exchange_rate("USDT", "USD")
        if not usd_rate.is_finite() or usd_rate <= 0:
            raise GatewayError("exchange_rate_unavailable")
        base_usdt = Decimal("15") / usd_rate
        amount = await quote_currency(base_usdt, currency, client, from_usdt=True)
        rub_amount = Decimal(await quote_currency(base_usdt, "RUB", client, from_usdt=True)) / 100
        snapshot = {**snapshot, "manager_owner_id": manager, "period_days": 7, "offer": offer}
    else:
        rub_amount = Decimal(snapshot["rub"])
        amount = await quote_currency(rub_amount, currency, client)
    snapshot = {**snapshot, "request": intent}
    async with independent_session() as session, session.begin():
        await account(session, owner_id)
        # The owner lock also serializes retries creating intents on separate replicas.
        old = await session.scalar(select(GatewayCheckout).where(GatewayCheckout.idempotency_key == key))
        if old:
            if old.payer_id != owner_id or old.method != method or old.snapshot.get("request") != intent:
                raise GatewayError("idempotency_mismatch")
            return old
        pending = await session.scalar(select(GatewayCheckout).where(
            GatewayCheckout.payer_id == owner_id,
            GatewayCheckout.is_test == settings.gateway_test,
            GatewayCheckout.snapshot["request"] == intent,
            or_(GatewayCheckout.status.in_(("queued", "fallback", "creating", "binding", "pending", "review")),
                (GatewayCheckout.status == "paid") & GatewayCheckout.applied_at.is_(None)))
            .order_by(GatewayCheckout.created_at.desc()).limit(1))
        if pending:
            return pending
        expires = datetime.now(UTC) + timedelta(minutes=15)
        target: Any
        if top_up is not None:
            target = WalletOperation(owner_id=owner_id, idempotency_key=key, kind="top_up", amount=value,
                description="Пополнение баланса Gramly", snapshot={**snapshot, "gateway": True}, expires_at=expires)
            session.add(target)
            await session.flush()
            target_kind = "wallet"
        else:
            from .models import Plan
            current_plan = await session.get(Plan, plan_id)
            if current_plan is None:
                raise GatewayError("price_unconfigured")
            target = await create_payment(session, owner_id=owner_id, plan=current_plan, provider="hosted",
                amount_rub=rub_amount, original_amount=Decimal(amount) / 100, original_currency=currency,
                period_days=int(snapshot["period_days"]), offer=offer, purchase_snapshot=snapshot)
            target_kind = "subscription"
        return await enqueue(session, GatewayCheckout, key=key, target_kind=target_kind, target_id=target.id,
            payer_id=owner_id, method=method, amount=amount, currency=currency, is_test=settings.gateway_test,
            snapshot=snapshot, expires_at=expires)


async def notify(session: AsyncSession, row: Any, event: str) -> None:
    from .private_subscriptions import queue_notice
    target: Any
    if row.target_kind == "wallet":
        target = await session.get(WalletOperation, uuid.UUID(row.target_id), with_for_update=True)
    else:
        target = await session.get(Payment, int(row.target_id), with_for_update=True)
    if not target or target.owner_id != row.payer_id:
        raise GatewayError("payment_owner_mismatch")
    receipt = ("wallet:" if row.target_kind == "wallet" else "payment:") + row.target_id
    if event == "invoice":
        target.invoice_url = row.invoice_url
        if row.target_kind == "wallet":
            target.invoice_id = "gateway:" + row.id
        else:
            target.provider, target.provider_invoice_id = row.provider, row.external_id
        total = (f"К оплате с комиссией: {Decimal(row.charged_amount) / 100:.2f} {row.currency}." if row.charged_amount is not None
                 else "Итоговую сумму с комиссией покажет платёжный сервис.")
        await queue_notice(session, owner_id=row.payer_id, key=f"gateway:{row.id}:invoice",
            title="Пополнение баланса Gramly", button_text="Перейти к оплате", button_url=row.invoice_url, body=f"Тариф: {Decimal(row.amount) / 100:.2f} {row.currency}.\n{total}",
            ui={"receipt_key": receipt, "event": "invoice", "temporary": True})
    else:
        if row.target_kind == "wallet":
            target.error = "gateway_" + (row.error or event)
            if event in {"failed", "expired"}:
                target.status = "failed"
            elif event == "review":
                target.activation = "review"
        await queue_notice(session, owner_id=row.payer_id, key=f"gateway:{row.id}:{event}",
            title="Проверка платежа" if event == "review" else "Счёт недоступен",
            body="Повторно платить не нужно. Подробности — в истории платежей; помощь — /paysupport."
                 if event == "review" else "Выберите способ оплаты заново.",
            ui={"receipt_key": receipt, "event": event, "temporary": True})


async def apply(session: AsyncSession, row: Any, event: str) -> None:
    from .finance import FinanceError, refund_payment, settle_payment
    from .wallet import account, incident, notice, post
    if row.target_kind == "wallet":
        wallet = await account(session, row.payer_id)
        target = await session.get(WalletOperation, uuid.UUID(row.target_id), with_for_update=True)
        if not target or target.owner_id != row.payer_id or not target.snapshot.get("gateway"):
            raise GatewayError("payment_owner_mismatch")
        if event == "refunded":
            await incident(session, target, "gateway_refund_review")
        elif target.status != "succeeded":
            if target.status not in {"pending", "failed"}:
                raise GatewayError("fulfillment_requires_review")
            target.invoice_id = "gateway:" + row.id
            target.error, target.activation = "", ""
            post(session, wallet, target)
            await notice(session, target, "paid", f"Пополнение +{target.amount:.2f} USDT. Баланс: {wallet.balance:.2f} USDT.")
        return
    await account(session, row.payer_id)
    payment = await session.get(Payment, int(row.target_id), with_for_update=True)
    if (not payment or payment.owner_id != row.payer_id
            or payment.original_currency != row.currency or payment.original_amount != Decimal(row.amount) / 100):
        raise GatewayError("payment_owner_mismatch")
    if event == "refunded":
        if payment.status in {"created", "expired", "failed"}:
            # A refund observed before fulfillment must never activate the subscription first.
            payment.status, payment.refunded_at = "refunded", datetime.now(UTC)
            return
        try:
            await refund_payment(session, payment.id, reason="Gateway refund", commit=False)
        except FinanceError:
            raise GatewayError("fulfillment_requires_review") from None
        return
    payment.provider = row.provider
    try:
        await settle_payment(session, payment_id=payment.id, provider_invoice_id=row.external_id,
            paid_at=row.paid_at or datetime.now(UTC), original_amount=Decimal(row.amount) / 100,
            original_currency=row.currency, paid_asset=None, exchange_rate_rub=None,
            verified_payload={"gateway_checkout": row.id, "method": row.method}, commit=False)
    except FinanceError:
        raise GatewayError("fulfillment_requires_review") from None


async def tick(sessions: Any, client: Any) -> bool:
    settings = get_settings()
    worked = await step(sessions, settings, GatewayCheckout, client, prefix="h_", notify=notify, apply=apply)
    relayed = await relay(sessions, GatewaySignal, settings, client)
    return worked or relayed
