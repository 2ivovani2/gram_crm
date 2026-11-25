import asyncio
import hashlib
import hmac
import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select, text, update
from test_circles import context

from gramly_partners.circles_gateways import buy, offer, tick, ticket
from gramly_partners.circles_models import Customer, Order, Pack
from gramly_partners.gateway_models import GatewayCheckout
from gramly_partners.models import Outbox, utcnow

pytestmark = pytest.mark.asyncio


async def setup(app):
    sessions, settings, keyring = context(app)
    settings.circles_direct_sales = settings.circles_direct_checkout_enabled = True
    settings.gateways_enabled = True
    settings.gateway_methods = ["sbp", "stripe", "card", "cashcrypto"]
    settings.gateway_test = settings.telegram_test_environment = True
    settings.gateway_bigpay_api_key = "sk_test_fake"
    settings.gateway_rotation_epoch = utcnow() - timedelta(hours=1)
    async with sessions() as session, session.begin():
        user = Customer(telegram_id=8901, is_test=True, name="Test")
        pack = Pack(kind="views", units=10, price_cents=500, rub_price_cents=5000, published=True)
        session.add_all([user, pack])
        await session.flush()
        user_id, pack_id = user.id, pack.id
    return sessions, settings, keyring, user_id, pack_id


async def intent(sessions, settings, keyring, user_id, pack_id, *, revision=None, request_key="screen-1"):
    async with sessions() as session, session.begin():
        user = await session.get(Customer, user_id, with_for_update=True)
        session.info["circles_screen"] = {"customer": user, "settings": settings, "force_send": True}
        quote = await offer(session, "views", pack_id, "sbp")
        await buy(session, settings, keyring, user, "sbp", "views", pack_id, revision or ticket(quote),
                  request_key=request_key)


def provider(request):
    path = request.url.path
    if path.endswith("create_paylink"):
        return httpx.Response(201, json={"external_id": "test-payment", "amount": "50", "base_amount": "50",
            "client_commission_share_percent": "100", "merchant_credit_amount": "50", "currency": "RUB",
            "is_test": True, "paylink": "/test-pay/test-payment"})
    if path.endswith("get_requisites"):
        return httpx.Response(201, json={"external_id": "test-payment", "amount": "54", "currency": "RUB"})
    return httpx.Response(201, json={"external_id": "test-payment", "status": "COMPLETED", "amount": "54",
                                   "currency": "RUB"})


async def make_due(sessions):
    # Advance the persisted schedule instead of sleeping through provider polling/backoff in tests.
    async with sessions() as session, session.begin():
        await session.execute(update(GatewayCheckout).values(due_at=utcnow()))


async def test_two_replicas_credit_once_and_fee_does_not_buy_extra_views(app):
    sessions, settings, keyring, user_id, pack_id = await setup(app)
    await intent(sessions, settings, keyring, user_id, pack_id)
    await intent(sessions, settings, keyring, user_id, pack_id)
    calls = []
    def handle(request):
        calls.append(request.url.path)
        return provider(request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        for _ in range(4):
            await asyncio.gather(tick(sessions, settings, keyring, client), tick(sessions, settings, keyring, client))
            await make_due(sessions)
        async with sessions() as session, session.begin():
            checkout = await session.scalar(select(GatewayCheckout))
            checkout.status = "pending"  # replay of a signed paid notification
            checkout.due_at = utcnow()
        await tick(sessions, settings, keyring, client)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(GatewayCheckout)) == 1
        assert await session.scalar(select(func.count()).select_from(Order)) == 1
        assert (await session.get(Customer, user_id)).views == 10
        checkout = await session.scalar(select(GatewayCheckout))
        order = await session.scalar(select(Order))
        assert checkout.amount == 5000 and checkout.charged_amount == 5400
        assert checkout.applied_at and order.status == "paid"
        assert order.gateway_amount == 5000 and order.price_cents is None
        rows = await session.scalars(select(Outbox).where(Outbox.method == "sendMessage"))
        texts = [json.loads(keyring.decrypt(r.payload_ciphertext)).get("text", "") for r in rows]
        assert sum("Оплата подтверждена" in text and "10 просмотров" in text for text in texts) == 1
    assert sum(p.endswith("create_paylink") for p in calls) == 1


async def test_ambiguous_bigpay_create_is_not_retried(app):
    sessions, settings, keyring, user_id, pack_id = await setup(app)
    await intent(sessions, settings, keyring, user_id, pack_id)
    calls = []
    def timeout(request):
        calls.append(request)
        raise httpx.ReadTimeout("test", request=request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
        await tick(sessions, settings, keyring, client)
        await tick(sessions, settings, keyring, client)
    async with sessions() as session:
        checkout = await session.scalar(select(GatewayCheckout))
        assert checkout.status == "review" and checkout.external_id is None
        assert (await session.get(Customer, user_id)).views == 0
    assert len(calls) == 1


async def test_old_quote_and_wrong_currency_cannot_grant_access(app):
    sessions, settings, keyring, user_id, pack_id = await setup(app)
    await intent(sessions, settings, keyring, user_id, pack_id, revision="0" * 12)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(GatewayCheckout)) == 0
    await intent(sessions, settings, keyring, user_id, pack_id)
    def wrong_currency(request):
        if request.url.path.endswith("check_status"):
            return httpx.Response(200, json={"external_id": "test-payment", "status": "COMPLETED",
                                           "amount": "54", "currency": "USD"})
        return provider(request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(wrong_currency)) as client:
        for _ in range(3):
            await tick(sessions, settings, keyring, client)
            await make_due(sessions)
    async with sessions() as session:
        assert (await session.scalar(select(GatewayCheckout))).status == "review"
        assert (await session.get(Customer, user_id)).views == 0


async def test_unavailable_primary_falls_back_before_creating_any_invoice(app):
    sessions, settings, keyring, user_id, pack_id = await setup(app)
    settings.gateway_cispay_shop_id = "00000000-0000-0000-0000-000000000001"
    settings.gateway_cispay_api_key = "cis_sec_fake"
    await intent(sessions, settings, keyring, user_id, pack_id)
    paths = []
    def handle(request):
        paths.append(request.url.path)
        if request.url.host == "api.cispay.app":
            return httpx.Response(401, json={"detail": "fake"})
        return provider(request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        for _ in range(5):
            await tick(sessions, settings, keyring, client)
            await make_due(sessions)
    assert "/payments" not in paths
    assert sum(p.endswith("create_paylink") for p in paths) == 1
    async with sessions() as session:
        checkout = await session.scalar(select(GatewayCheckout))
        assert checkout.provider == "bigpay" and checkout.status == "paid"
        assert (await session.get(Customer, user_id)).views == 10


async def test_disabled_new_checkout_preserves_reconciliation_of_existing_invoice(app):
    sessions, settings, keyring, user_id, pack_id = await setup(app)
    await intent(sessions, settings, keyring, user_id, pack_id)
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        await tick(sessions, settings, keyring, client)
        settings.gateways_enabled = False
        await tick(sessions, settings, keyring, client)
        await make_due(sessions)
        await tick(sessions, settings, keyring, client)
        await tick(sessions, settings, keyring, client)
    async with sessions() as session:
        assert (await session.get(Customer, user_id)).views == 10
        assert (await session.scalar(select(GatewayCheckout))).status == "paid"


@pytest.mark.parametrize("merchant,expected", [("0", 0), ("unavailable", None)])
async def test_optional_merchant_fact_cannot_lose_a_known_invoice(app, merchant, expected):
    sessions, settings, keys, user_id, pack_id = await setup(app)
    await intent(sessions, settings, keys, user_id, pack_id)
    calls=[]
    def handle(request):
        calls.append(request.url.path)
        response=provider(request).json()
        if request.url.path.endswith("create_paylink"):
            response["merchant_credit_amount"]=merchant
        return httpx.Response(201,json=response)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        for _ in range(4):
            await tick(sessions,settings,keys,client)
            await make_due(sessions)
    async with sessions() as session:
        checkout=await session.scalar(select(GatewayCheckout))
        assert checkout.external_id=="test-payment" and checkout.status=="paid"
        assert checkout.merchant_amount==expected
        assert (await session.get(Customer,user_id)).views==10
    assert sum(p.endswith("create_paylink") for p in calls)==1


@pytest.mark.parametrize("kind", ["views", "clip", "author"])
async def test_each_hosted_purchase_uses_frozen_composition_and_single_grant(app, kind):
    from test_circles_payment_methods import setup as catalog_setup

    from gramly_partners.circles_models import AuthorAccess, ClipAccess
    sessions, settings, keys, targets = await catalog_setup(app)
    from test_circles import tap
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user_id = user.id
        session.info["circles_screen"] = {"customer": user, "settings": settings, "force_send": True}
        quote = await offer(session, kind, targets[kind], "sbp")
        amount = quote[0]
        await buy(session, settings, keys, user, "sbp", kind, targets[kind], ticket(quote), request_key="one")
    def handle(request):
        response = provider(request).json()
        response["amount"] = str(amount / 100)
        if "base_amount" in response:
            response["base_amount"] = response["merchant_credit_amount"] = response["amount"]
        return httpx.Response(201, json=response)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        for _ in range(4):
            await tick(sessions, settings, keys, client)
            await make_due(sessions)
    async with sessions() as session:
        assert (await session.scalar(select(Order))).status == "paid"
        assert (await session.get(Customer, user_id)).views == (10 if kind == "views" else 0)
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == (kind != "views")
        assert await session.scalar(select(func.count()).select_from(AuthorAccess)) == (kind == "author")


async def test_signed_cispay_relay_replay_and_refund_never_double_grant_or_make_views_negative(app):
    from gramly_partners.gateway_webhooks import router
    sessions, settings, keys, user_id, pack_id = await setup(app)
    settings.gateway_cispay_shop_id = "test-shop"
    settings.gateway_cispay_api_key = "cis_sec_fake"
    settings.gateway_bigpay_api_key = ""
    settings.gateway_relay_secret = "test-only-relay-secret"
    await intent(sessions, settings, keys, user_id, pack_id)
    native_status = "PAID"
    def handle(request):
        if request.url.path.endswith("capabilities"):
            return httpx.Response(200, json={"store_id":"test-shop","is_active":True,"payment_methods":[
                {"payment_method":"SBP","is_active":True,"customer_fee_share_percent":10000}]})
        if request.method == "POST":
            data=json.loads(request.content)
            return httpx.Response(201,json={"id":"cis-test","order_id":data["order_id"],"amount":5000,
                "payment_url":"https://cispay.app/pay/test","charged_amount":5400})
        return httpx.Response(200,json={"id":"cis-test","order_id":request.url.params.get("order_id") or order_id,
            "amount":5000,"currency":"RUB","payment_method":"SBP","is_sandbox":True,"status":native_status})
    async with sessions() as session:
        checkout=await session.scalar(select(GatewayCheckout))
        order_id="c_"+checkout.id
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        for _ in range(4):
            await tick(sessions,settings,keys,client)
            await make_due(sessions)
        app.include_router(router)
        raw=json.dumps({"order_id":order_id,"is_test":True,"status":"PAID"}).encode()
        signature=hmac.new(settings.gateway_relay_secret.encode(),raw,hashlib.sha256).hexdigest()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://internal.test") as receiver:
            for _ in range(2):
                assert (await receiver.post('/internal/payments/cispay/events',content=raw,
                    headers={"X-Gramly-Gateway-Signature":signature})).status_code==200
                await tick(sessions,settings,keys,client)
            assert (await receiver.post('/internal/payments/cispay/events',content=raw+b" ",
                headers={"X-Gramly-Gateway-Signature":signature})).status_code==403
            native_status="REFUNDED"
            await receiver.post('/internal/payments/cispay/events',content=raw,
                headers={"X-Gramly-Gateway-Signature":signature})
            await tick(sessions,settings,keys,client)
    async with sessions() as session:
        assert (await session.get(Customer,user_id)).views==10
        assert (await session.scalar(select(Order))).status=="refunded"
        assert (await session.scalar(select(GatewayCheckout))).status=="refunded"
        assert await session.scalar(text("SELECT count(*) FROM gramly_gateway_event WHERE status IN ('paid','refunded')"))==2


@pytest.mark.parametrize("refund_unexpected", [False, True])
async def test_verified_money_survives_paid_and_refund_fulfillment_review(app, refund_unexpected):
    from gramly_gateways import GatewayError
    from gramly_gateways.runtime import step

    from gramly_partners.circles_analytics_collect import financial_fact
    from gramly_partners.circles_analytics_models import AnalyticsFinance, AnalyticsFinanceTotal
    from gramly_partners.circles_gateways import notify
    from gramly_partners.circles_payment_analytics import breakdown

    sessions, settings, keys, user_id, pack_id = await setup(app)
    settings.gateway_cispay_shop_id, settings.gateway_cispay_api_key = "test-shop", "cis_sec_fake"
    settings.gateway_bigpay_api_key = ""
    await intent(sessions, settings, keys, user_id, pack_id)
    async with sessions() as session:
        checkout_id = (await session.scalar(select(GatewayCheckout))).id
    status = "PAID"
    def handle(request):
        if request.url.path.endswith("capabilities"):
            return httpx.Response(200, json={"store_id":"test-shop", "is_active":True, "payment_methods":[
                {"payment_method":"SBP", "is_active":True, "customer_fee_share_percent":10000}]})
        if request.method == "POST":
            return httpx.Response(201, json={"id":"cis-review", "order_id":"c_"+checkout_id, "amount":5000,
                "payment_url":"https://cispay.app/pay/test", "charged_amount":5400})
        return httpx.Response(200, json={"id":"cis-review", "order_id":"c_"+checkout_id, "amount":5000,
            "currency":"RUB", "payment_method":"SBP", "is_sandbox":True, "status":status})
    async def notification(session, row, event):
        await notify(session, settings, keys, row, event)
    async def rejected(session, row, event):
        # A partial product mutation must roll back without erasing authenticated money evidence.
        order = await session.get(Order, row.target_id)
        order.units = 999
        await session.flush()
        if event == "refunded" and refund_unexpected:
            raise ValueError("Synthetic product correction failure")
        raise GatewayError("fulfillment_requires_review")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        for _ in range(3):
            await step(sessions, settings, GatewayCheckout, client, prefix="c_", notify=notification, apply=rejected)
            await make_due(sessions)
        async with sessions() as session, session.begin():
            order = await session.scalar(select(Order))
            await financial_fact(session, "order", order.id)
            fact = await session.get(AnalyticsFinance, "order:"+order.id)
            assert fact.payment_status == "paid" and fact.confirmed_at and order.status == "pending"
        await step(sessions, settings, GatewayCheckout, client, prefix="c_", notify=notification, apply=rejected)
        async with sessions() as session, session.begin():
            order = await session.scalar(select(Order))
            assert order.units == 10 and order.status == "review"
            notices = [json.loads(keys.decrypt(row.payload_ciphertext)) for row in
                       await session.scalars(select(Outbox).where(Outbox.method == "sendMessage"))]
            assert any("<b>Платёж проверяется</b>" in message["text"] for message in notices)
            assert not any("не подтверждена" in message["text"] for message in notices)
            assert not await session.scalar(select(Outbox.id).where(Outbox.method == "deleteMessage"))
            for _ in range(2):
                await financial_fact(session, "order", order.id)
            total = await session.get(AnalyticsFinanceTotal, (True, "views", 10))
            assert (total.paid, total.rub_cents, total.review) == (1, 5000, 1)
            checkout = await session.get(GatewayCheckout, checkout_id)
            checkout.status, checkout.due_at = "pending", utcnow()
        status = "REFUNDED"
        await step(sessions, settings, GatewayCheckout, client, prefix="c_", notify=notification, apply=rejected)
    async with sessions() as session, session.begin():
        order = await session.scalar(select(Order))
        checkout = await session.get(GatewayCheckout, checkout_id)
        assert order.units == 10 and checkout.status == order.status == "review"
        assert await session.scalar(text("SELECT count(*) FROM gramly_gateway_event WHERE status IN ('paid','refunded')")) == 2
        for _ in range(2):
            await financial_fact(session, "order", order.id)
        fact = await session.get(AnalyticsFinance, "order:"+order.id)
        assert fact.payment_status == "refunded" and fact.status == "review"
        total = await session.get(AnalyticsFinanceTotal, (True, "views", 10))
        assert (total.paid, total.rub_cents, total.review) == (0, 0, 1)
        result = breakdown([fact], fact.created_at-timedelta(seconds=1), utcnow())[0]
        assert (result["paid"], result["refunded"], result["review"]) == (1, 1, 1)
        assert (await session.get(Customer, user_id)).views == 0


async def test_unchanged_pending_poll_does_not_feed_the_analytics_queue(app):
    from sqlalchemy import delete

    from gramly_partners.circles_analytics_models import AnalyticsFinanceChange
    sessions, settings, keys, user_id, pack_id = await setup(app)
    await intent(sessions, settings, keys, user_id, pack_id)
    def pending(request):
        response = provider(request).json()
        if request.url.path.endswith("check_status"):
            response["status"] = "PENDING"
        return httpx.Response(201, json=response)
    async with httpx.AsyncClient(transport=httpx.MockTransport(pending)) as client:
        for _ in range(2):
            await tick(sessions, settings, keys, client)
            await make_due(sessions)
        async with sessions() as session, session.begin():
            await session.execute(delete(AnalyticsFinanceChange))
        for _ in range(3):
            await tick(sessions, settings, keys, client)
            await make_due(sessions)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(AnalyticsFinanceChange)) == 0
        assert (await session.scalar(select(GatewayCheckout))).status == "pending"
