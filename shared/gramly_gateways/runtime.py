"""One leased checkout per tick; product effects and notices commit with its verified state."""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert

from .client import METHODS, GatewayError, Gateways, candidates, checkout_url, minor
from .schema import utcnow

logger = logging.getLogger(__name__)
ACTIVE = ("queued", "fallback", "creating", "binding", "pending", "paid")


def configured(settings: Any, provider: str) -> bool:
    return (bool(settings.gateway_cispay_shop_id and settings.gateway_cispay_api_key) if provider == "cispay"
            else bool(settings.gateway_bigpay_api_key.startswith(
                "sk_test_" if settings.gateway_test else "sk_live_")))


def available(settings: Any, method: str) -> bool:
    if not settings.gateways_enabled or method not in settings.gateway_methods or settings.gateway_rotation_epoch is None:
        return False
    return any(configured(settings, p) for p in providers(settings, method))


def providers(settings: Any, method: str) -> tuple[str, ...]:
    if getattr(settings, "gateway_cispay_preferred", False):
        return ("cispay",) if method in METHODS["cispay"] else ("bigpay",) if method in METHODS["bigpay"] else ()
    return candidates(method, settings.gateway_rotation_epoch)


def clients(settings: Any, client: Any) -> Gateways:
    return Gateways(client, shop_id=settings.gateway_cispay_shop_id, cis_key=settings.gateway_cispay_api_key,
                    big_key=settings.gateway_bigpay_api_key, is_test=settings.gateway_test)


async def enqueue(session: Any, Model: Any, *, key: str, target_kind: str, target_id: Any, payer_id: int, method: str, amount: int, currency: str,
                  is_test: bool, snapshot: dict[str, Any], expires_at: Any) -> Any:
    old = await session.scalar(select(Model).where(Model.idempotency_key == key))
    if old:
        if (old.target_kind, old.target_id, old.payer_id, old.method, old.amount, old.currency, old.is_test) != (
                target_kind, str(target_id), payer_id, method, amount, currency, is_test):
            raise GatewayError("idempotency_mismatch")
        return old
    row = Model(idempotency_key=key, target_kind=target_kind, target_id=str(target_id), payer_id=payer_id,
        method=method, amount=amount, currency=currency, is_test=is_test, snapshot=snapshot, expires_at=expires_at)
    session.add(row)
    await session.flush()
    return row


async def step(sessions: Any, settings: Any, Model: Any, client: Any, *, prefix: str, notify: Any, apply: Any) -> bool:
    now, lease = utcnow(), uuid4().hex
    async with sessions() as session, session.begin():
        row = await session.scalar(select(Model).where(Model.status.in_(ACTIVE), Model.due_at <= now,
            Model.is_test == settings.gateway_test,
            or_(Model.lease_until.is_(None), Model.lease_until < now),
            or_(Model.status != "paid", Model.applied_at.is_(None)))
            .order_by(Model.due_at, Model.id).with_for_update(skip_locked=True).limit(1))
        if not row:
            return False
        if row.status in {"queued", "fallback"}:
            if not available(settings, row.method) or row.expires_at <= now:
                row.status, row.error = "failed", "checkout_disabled_or_expired"
                await notify(session, row, "failed")
                return True
            choices = providers(settings, row.method)
            row.provider = row.provider if row.status == "fallback" and row.provider in choices else next(
                p for p in choices if configured(settings, p))
            row.status = "creating"
            creating = True
        else:
            creating = False
        row.lease, row.lease_until = lease, now + timedelta(seconds=60)
        row.attempts += 1
        await session.flush()
        session.expunge(row)
    gateways = clients(settings, client)
    order_id = prefix + row.id
    try:
        if row.status == "paid":
            raw, status = {}, "paid"
        elif creating:
            external, url, raw = await gateways.create(row.provider, method=row.method, order_id=order_id,
                amount=row.amount, currency=row.currency, customer_id=prefix + str(row.payer_id),
                ttl=max(60, int((row.expires_at - now).total_seconds())))
            # Save external ID before any rail-binding request: an error must not recreate this invoice.
            async with sessions() as session, session.begin():
                current = await session.get(Model, row.id, with_for_update=True)
                if current.lease != lease:
                    return True
                current.external_id, current.invoice_url, current.status = external, url, "binding"
                current.invoice_created_at = now
                charged = raw.get("charged_amount")
                if row.provider == "cispay" and type(charged) is int and charged >= row.amount:
                    current.charged_amount = charged
                if row.provider == "bigpay":
                    current.charged_amount = minor(raw["amount"])
                    if raw.get("merchant_credit_amount") is not None:
                        try:
                            current.merchant_amount = minor(raw["merchant_credit_amount"], allow_zero=True)
                            current.merchant_currency = row.currency
                        except GatewayError:
                            # Optional settlement facts must not discard a known payable invoice.
                            current.merchant_amount = current.merchant_currency = None
                current.lease = current.lease_until = None
                await notify(session, current, "observed")
            return True
        elif row.status == "binding":
            raw = await gateways.bind(row.provider, row.external_id, row.method)
            status = "pending"
        else:
            raw = await gateways.status(row.provider, external_id=row.external_id, order_id=order_id)
            external = row.external_id or raw.get("id")
            status = gateways.verify(row.provider, raw, external_id=external, order_id=order_id,
                amount=row.amount, currency=row.currency, method=row.method, charged_amount=row.charged_amount)
        async with sessions() as session, session.begin():
            current = await session.get(Model, row.id, with_for_update=True)
            if current.lease != lease:
                return True
            current.error = None
            if row.status == "binding":
                if row.provider == "bigpay" and raw.get("amount") is not None:
                    charged = minor(raw["amount"])
                    if charged < row.amount:
                        raise GatewayError("invoice_verification_mismatch")
                    current.charged_amount = charged
                current.status = status
                await notify(session, current, "invoice")
            else:
                current.external_id = current.external_id or raw.get("id")
                if current.external_id and not current.invoice_url and raw.get("payment_url"):
                    current.invoice_url = checkout_url(raw["payment_url"], current.provider)
                    await notify(session, current, "invoice")
                # Only fields explicitly supplied by the provider are financial evidence.
                if row.provider == "cispay":
                    for attr, field in [("charged_amount", "charged_amount"), ("merchant_amount", "merchant_revenue")]:
                        value = raw.get(field)
                        if type(value) is int and value >= 0:
                            setattr(current, attr, value)
                    if current.merchant_amount is not None:
                        current.merchant_currency = current.currency
                current.status = status
                source_paid = None
                if raw.get("paid_at"):
                    try:
                        source_paid = datetime.fromisoformat(raw["paid_at"].replace("Z", "+00:00"))
                        if source_paid.utcoffset() is None:
                            raise ValueError
                    except (ValueError, AttributeError, TypeError):
                        raise GatewayError("invoice_verification_mismatch") from None
                if row.status != "paid":
                    events = Model.__table__.metadata.tables["gramly_gateway_event"]
                    await session.execute(insert(events).values(checkout_id=row.id, status=status, observed_at=now,
                        source_paid_at=source_paid, currency=row.currency, amount=row.amount,
                        charged_amount=current.charged_amount, merchant_amount=current.merchant_amount,
                        merchant_currency=current.merchant_currency).on_conflict_do_nothing())
                if status == "paid":
                    if current.paid_at is None:
                        current.paid_at = source_paid or now
                    # Persist authenticated payment evidence before attempting a product grant.
                    if row.status == "paid" and current.applied_at is None:
                        await apply(session, current, "paid")
                        current.applied_at = now
                elif status == "refunded":
                    # Keep the authenticated refund when product correction needs manual review.
                    try:
                        async with session.begin_nested():
                            await apply(session, current, "refunded")
                    except Exception as exc:
                        logger.warning("gateway_refund_apply_failed class=%s", type(exc).__name__)
                        current.status = "review"
                        current.error = exc.code if isinstance(exc, GatewayError) else "fulfillment_requires_review"
                        await notify(session, current, "review")
                elif status in {"failed", "expired", "review"}:
                    await notify(session, current, status)
                if (status != row.status or current.charged_amount != row.charged_amount
                        or current.merchant_amount != row.merchant_amount
                        or current.merchant_currency != row.merchant_currency):
                    await notify(session, current, "observed")
            current.due_at = now if current.status == "paid" and current.applied_at is None else now + timedelta(seconds=30)
            current.lease = current.lease_until = None
    except GatewayError as exc:
        async with sessions() as session, session.begin():
            current = await session.get(Model, row.id, with_for_update=True)
            if current.lease != lease:
                return True
            current.error = exc.code
            if creating and exc.unavailable and not exc.ambiguous:
                fallback = [p for p in providers(settings, row.method)
                            if p != row.provider and configured(settings, p)]
                if fallback and row.attempts == 1:
                    # A definitive rejection happened before creating a payable invoice.
                    current.provider, current.status = fallback[0], "fallback"
                else:
                    current.status = "failed"
            elif row.provider == "bigpay" and row.external_id is None and exc.ambiguous:
                current.status = "review"
            elif exc.code in {"invoice_verification_mismatch", "invoice_mismatch", "invalid_checkout_url",
                              "payment_owner_mismatch", "purchase_owner_mismatch", "fulfillment_requires_review"}:
                current.status = "review"
            elif creating and not exc.ambiguous:
                current.status = "failed"
            elif current.status in {"creating", "binding"} and current.expires_at <= now:
                current.status = "review"
            if current.status in {"review", "failed"}:
                await notify(session, current, current.status)
            current.due_at = now + timedelta(seconds=min(300, 15 * 2 ** min(current.attempts, 4)))
            current.lease = current.lease_until = None
    return True


async def loop(stop: asyncio.Event, tick: Callable[[], Awaitable[bool]]) -> None:
    while not stop.is_set():
        try:
            worked = await tick()
        except Exception as exc:
            logger.warning("gateway_tick_failed class=%s", type(exc).__name__)
            worked = False
        try:
            await asyncio.wait_for(stop.wait(), timeout=0.1 if worked else 1)
        except TimeoutError:
            pass
