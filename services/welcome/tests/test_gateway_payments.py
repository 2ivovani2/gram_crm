from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from gramly_gateways import GatewayError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import gateways
from gramly_welcome.config import Settings
from gramly_welcome.db import ApplicationSession
from gramly_welcome.gateway_models import GatewayCheckout
from gramly_welcome.models import Owner, Payment, Plan, Subscription, WalletAccount, WalletEntry

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="isolated PostgreSQL required")]


@pytest_asyncio.fixture
async def checkout_context(monkeypatch: pytest.MonkeyPatch) -> Any:
    url = os.environ["WELCOME_TEST_DATABASE_URL"]
    assert "_test" in url.rsplit("/", 1)[-1]
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, class_=ApplicationSession, expire_on_commit=False)
    settings = Settings(gateways_enabled=True, gateway_methods=["sbp", "stripe"], gateway_test=True,
        gateway_bigpay_api_key="sk_test_fake", gateway_rotation_epoch=datetime.now(UTC)-timedelta(hours=8))
    monkeypatch.setattr(gateways, "get_settings", lambda: settings)
    monkeypatch.setattr(gateways, "independent_session", sessions)
    crypto = AsyncMock()
    async def rate(source: str, target: str) -> Decimal:
        return Decimal("90") if target == "RUB" else Decimal("1.02")
    crypto.exchange_rate.side_effect = rate
    monkeypatch.setattr(gateways, "CryptoPayClient", lambda *args: crypto)
    async with sessions() as session, session.begin():
        owner = Owner(telegram_id=-(uuid.uuid4().int % 1_000_000_000_000))
        session.add(owner)
        plan = await session.scalar(select(Plan).where(Plan.slug == "business"))
        assert plan is not None
        plan.price_rub, plan.crypto_pay_enabled = Decimal("900"), True
        await session.flush()
        owner_id = owner.id
    yield sessions, settings, owner_id
    async with sessions() as session, session.begin():
        await session.execute(update(GatewayCheckout).where(GatewayCheckout.payer_id == owner_id,
            GatewayCheckout.status.in_(("queued", "fallback", "creating", "binding", "pending")))
            .values(status="review", error="test_finished"))
    await engine.dispose()


def transport(calls: list[str]) -> httpx.MockTransport:
    financial: dict[str, str] = {}
    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        data = json.loads(request.content)
        if request.url.path.endswith(("create_paylink", "create_stripe_paylink")):
            base = Decimal(str(data["amount"]))
            financial.update(amount=str(base * Decimal("1.10")), base=str(base), currency=data["currency"])
            return httpx.Response(201, json={"external_id": "test-" + uuid.uuid4().hex,
                "amount": str(base) if data["currency"] == "RUB" else financial["amount"], "base_amount": str(base),
                "client_commission_share_percent": "100", "is_test": True, "merchant_credit_amount": str(base),
                "currency": data["currency"], "paylink": "/test-pay/test-checkout"})
        return httpx.Response(201, json={"external_id": data["external_id"], "amount": financial["amount"],
            "currency": financial["currency"], "status": "COMPLETED"})
    return httpx.MockTransport(handle)


async def finish(sessions: Any, client: httpx.AsyncClient) -> None:
    for _ in range(4):
        await asyncio.gather(gateways.tick(sessions, client), gateways.tick(sessions, client))
        async with sessions() as session, session.begin():
            await session.execute(update(GatewayCheckout).values(due_at=datetime.now(UTC)))


async def test_wallet_credit_is_nominal_usdt_and_exactly_once(checkout_context: Any) -> None:
    sessions, _, owner_id = checkout_context
    key = "test-wallet:" + uuid.uuid4().hex
    row = await gateways.create(owner_id, "sbp", key=key, top_up="10")
    same = await gateways.create(owner_id, "sbp", key=key, top_up="10")
    assert row.id == same.id and row.amount == 90000
    calls: list[str] = []
    async with httpx.AsyncClient(transport=transport(calls)) as client:
        await finish(sessions, client)
    async with sessions() as session:
        assert (await session.get(WalletAccount, owner_id)).balance == Decimal("10.00")
        assert await session.scalar(select(func.count()).select_from(WalletEntry).where(WalletEntry.owner_id == owner_id)) == 1
        checkout = await session.get(GatewayCheckout, row.id)
        assert checkout.status == "paid" and checkout.charged_amount == 99000
    assert sum(p.endswith("create_paylink") for p in calls) == 1


async def test_subscription_uses_crypto_quote_and_activates_once(checkout_context: Any) -> None:
    sessions, _, owner_id = checkout_context
    row = await gateways.create(owner_id, "stripe", key="test-sub:"+uuid.uuid4().hex)
    assert row.amount == 1020  # RUB price / USDT-RUB rate * USDT-USD rate, never an assumed 1:1.
    calls: list[str] = []
    async with httpx.AsyncClient(transport=transport(calls)) as client:
        await finish(sessions, client)
        async with sessions() as session, session.begin():
            checkout = await session.get(GatewayCheckout, row.id, with_for_update=True)
            checkout.status, checkout.due_at = "pending", datetime.now(UTC)
        await gateways.tick(sessions, client)
    async with sessions() as session:
        payment = await session.get(Payment, int(row.target_id))
        assert payment.status == "paid" and payment.provider == "bigpay"
        assert payment.original_amount == Decimal("10.20") and payment.original_currency == "USD"
        subscriptions = list(await session.scalars(select(Subscription).where(Subscription.owner_id == owner_id)))
        assert len(subscriptions) == 1
        assert subscriptions[0].ends_at - subscriptions[0].starts_at == timedelta(days=30)
    assert sum(p.endswith("create_stripe_paylink") for p in calls) == 1


async def test_repeated_click_reuses_invoice_but_idempotency_cannot_change_purchase(checkout_context: Any) -> None:
    _, _, owner_id = checkout_context
    key = "test-wallet:" + uuid.uuid4().hex
    first = await gateways.create(owner_id, "sbp", key=key, top_up="10")
    again = await gateways.create(owner_id, "sbp", key=key+":click2", top_up="10.00")
    assert again.id == first.id
    other_method = await gateways.create(owner_id, "stripe", key=key+":other-method", top_up="10")
    assert other_method.id == first.id and other_method.method == "sbp"
    with pytest.raises(GatewayError, match="idempotency_mismatch"):
        await gateways.create(owner_id, "sbp", key=key, top_up="20")


async def test_native_expiry_and_retention_leave_hosted_finances_untouched(checkout_context: Any) -> None:
    from gramly_welcome.billing import purge_one_terminal_payment, reconcile_one_expired_payment
    from gramly_welcome.finance import PAYMENT_SETTLEMENT_GRACE
    sessions, _, owner_id = checkout_context
    row = await gateways.create(owner_id, "sbp", key="test-expiry:"+uuid.uuid4().hex)
    async with sessions() as session, session.begin():
        payment = await session.get(Payment, int(row.target_id))
        assert payment is not None
        payment.expires_at = datetime.now(UTC) - PAYMENT_SETTLEMENT_GRACE - timedelta(days=1)
    # Other fixtures can contain native payments; process bounded native cleanup until none remain.
    async with sessions() as session:
        for _ in range(100):
            result = await reconcile_one_expired_payment(session, None)
            if result is None or result[1] == "retry":
                break
        payment = await session.get(Payment, int(row.target_id))
        assert payment is not None and payment.status == "created"
        payment.status = "failed"
        await session.commit()
        for _ in range(100):
            if await purge_one_terminal_payment(session) is None:
                break
        assert await session.get(Payment, int(row.target_id)) is not None


async def test_fulfillment_business_rejection_is_quarantined_not_recreated(checkout_context: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome import finance
    sessions, _, owner_id = checkout_context
    row = await gateways.create(owner_id, "stripe", key="test-review:"+uuid.uuid4().hex)
    async def reject(*args: Any, **kwargs: Any) -> None:
        raise finance.FinanceError("test business rejection")
    monkeypatch.setattr(finance, "settle_payment", reject)
    calls: list[str] = []
    async with httpx.AsyncClient(transport=transport(calls)) as client:
        await finish(sessions, client)
    async with sessions() as session:
        checkout = await session.get(GatewayCheckout, row.id)
        payment = await session.get(Payment, int(row.target_id))
        assert checkout.status == "review" and checkout.applied_at is None
        assert payment is not None and payment.status == "created"
        assert await session.scalar(select(func.count()).select_from(Subscription).where(Subscription.owner_id == owner_id)) == 0
    assert sum(p.endswith("create_stripe_paylink") for p in calls) == 1


async def test_repeated_signed_hint_can_wake_late_payment_after_prior_delivery(checkout_context: Any) -> None:
    import hashlib
    import hmac

    from gramly_gateways.webhooks import admit

    from gramly_welcome.gateway_models import GatewaySignal
    sessions, settings, _ = checkout_context
    settings.gateway_cispay_shop_id = "test-shop"
    settings.gateway_cispay_api_key = "cis_sec_fake"
    order = "c_" + uuid.uuid4().hex
    raw = json.dumps({"store_id":"test-shop","order_id":order,"status":"PAID","is_sandbox":True}).encode()
    signature = hmac.new(b"cis_sec_fake",raw,hashlib.sha256).hexdigest()
    async with sessions() as session, session.begin():
        await admit(session,GatewayCheckout,GatewaySignal,settings,raw,signature)
        signal = await session.scalar(select(GatewaySignal).where(GatewaySignal.order_id == order))
        signal.delivered_at = datetime.now(UTC)
        signal.due_at = datetime.now(UTC) + timedelta(hours=1)
    async with sessions() as session, session.begin():
        await admit(session,GatewayCheckout,GatewaySignal,settings,raw,signature)
        rows = list(await session.scalars(select(GatewaySignal).where(GatewaySignal.order_id == order)))
        assert len(rows) == 1 and rows[0].delivered_at is None
        assert rows[0].due_at <= datetime.now(UTC)
