from datetime import timedelta

import pytest
from sqlalchemy import func, select
from test_circles import tap
from test_circles_payment_methods import buttons, screen
from test_circles_payment_methods import setup as base_setup

from gramly_partners.circles_gateways import buy, offer, ticket
from gramly_partners.circles_models import Author, Clip, Customer, Order, Pack
from gramly_partners.gateway_models import GatewayCheckout
from gramly_partners.models import utcnow

pytestmark = pytest.mark.asyncio


async def setup(app):
    sessions, settings, keys, targets = await base_setup(app)
    settings.gateway_methods = ["sbp", "stripe", "cashcrypto"]
    settings.gateway_cispay_shop_id = "00000000-0000-0000-0000-000000000001"
    settings.gateway_cispay_api_key = "cis_sec_fake"
    return sessions, settings, keys, targets


@pytest.mark.parametrize("method", ["stripe", "cashcrypto"])
async def test_usd_filter_precedes_pagination_and_keeps_one_dollar(app, method):
    sessions, settings, keys, targets = await setup(app)
    async with sessions() as session, session.begin():
        (await session.get(Pack, targets["views"])).price_cents = 25
        session.add_all([Pack(kind="views", units=20+i, price_cents=99, published=True) for i in range(11)])
        allowed = [Pack(kind="views", units=100+i, price_cents=price, published=True) for i, price in enumerate([100, 130])]
        session.add_all(allowed)
        await session.flush()
        expected = {str(p.id) for p in allowed}
    await tap(sessions, settings, keys, 301, f"method:views:{method}:0")
    message = await screen(sessions, keys)
    actual = {b["callback_data"].partition("~")[0].split(":")[4] for b in buttons(message)
              if b.get("callback_data", "").startswith("circles:cash:")}
    assert actual == expected
    assert "0.25" not in message["text"] and "0.99" not in message["text"]
    assert any("1.00 USD" in b["text"] for b in buttons(message))
    assert not any(b["text"] == "Далее" for b in buttons(message))
    async with sessions() as session:
        assert (await session.get(Pack, targets["views"])).price_cents == 25


async def test_only_supported_methods_remain_when_all_usd_prices_are_small(app):
    sessions, settings, keys, targets = await setup(app)
    async with sessions() as session, session.begin():
        (await session.get(Pack, targets["views"])).price_cents = 25
    await tap(sessions, settings, keys, 301, "shop:views:0")
    choices = [b["text"] for b in buttons(await screen(sessions, keys))]
    assert "Crypto Pay" in choices and "Telegram Stars" in choices and "СБП · ₽" in choices
    assert not any("Stripe" in label or "Криптовалюта" in label for label in choices)
    await tap(sessions, settings, keys, 301, "method:views:crypto:0")
    assert any("0.25 USD" in b["text"] for b in buttons(await screen(sessions, keys)))
    await tap(sessions, settings, keys, 301, "method:views:stripe:0")
    assert "от 1.00 USD" in (await screen(sessions, keys))["text"]


@pytest.mark.parametrize("kind", ["clip", "author"])
@pytest.mark.parametrize("amount", [99, 100])
async def test_direct_product_methods_follow_the_same_threshold(app, kind, amount):
    sessions, settings, keys, targets = await setup(app)
    async with sessions() as session, session.begin():
        (await session.get(Clip if kind == "clip" else Author, targets[kind])).price_cents = amount
    await tap(sessions, settings, keys, 301, f"offer:{kind}:{targets[kind]}")
    labels = [b["text"] for b in buttons(await screen(sessions, keys))]
    assert any("Stripe" in s for s in labels) == (amount >= 100)
    assert any("Криптовалюта" in s for s in labels) == (amount >= 100)
    assert "Crypto Pay" in labels and "Telegram Stars" in labels


@pytest.mark.parametrize("method", ["stripe", "cashcrypto"])
@pytest.mark.parametrize("kind", ["views", "clip", "author"])
async def test_old_cheap_buttons_cannot_create_new_invoice(app, method, kind):
    sessions, settings, keys, targets = await setup(app)
    model = {"views": Pack, "clip": Clip, "author": Author}[kind]
    async with sessions() as session, session.begin():
        (await session.get(model, targets[kind])).price_cents = 25
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        session.info["circles_screen"] = {"customer": user, "settings": settings, "force_send": True}
        quote = await offer(session, kind, targets[kind], method)
        await buy(session, settings, keys, user, method, kind, targets[kind], ticket(quote), request_key="old-button")
    assert "от 1.00 USD" in (await screen(sessions, keys))["text"]
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        assert await session.scalar(select(func.count()).select_from(GatewayCheckout)) == 0
        assert (await session.get(model, targets[kind])).price_cents == 25


@pytest.mark.parametrize("invoice_url", [None, "https://cispay.app/pay/existing-test"])
async def test_minimum_keeps_existing_invoices_and_unresolved_attempts(app, invoice_url):
    sessions, settings, keys, targets = await setup(app)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        (await session.get(Pack, targets["views"])).price_cents = 25
        user = await session.scalar(select(Customer))
        order = Order(customer_id=user.id, pack_id=targets["views"], kind="views", units=10,
            provider="hosted", gateway_amount=25, gateway_currency="USD", gateway_method="cashcrypto",
            is_test=True, invoice_url=invoice_url, status="pending" if invoice_url else "queued",
            expires_at=utcnow() + timedelta(hours=1))
        session.add(order)
        await session.flush()
        identifier, original_status = order.id, order.status
        session.info["circles_screen"] = {"customer": user, "settings": settings, "force_send": True}
        quote = await offer(session, "views", targets["views"], "cashcrypto")
        await buy(session, settings, keys, user, "cashcrypto", "views", targets["views"], ticket(quote), request_key="existing")
    message = await screen(sessions, keys)
    if invoice_url:
        assert any(b.get("url") == invoice_url for b in buttons(message))
    else:
        assert "Ранее начатая заявка остаётся на сверке" in message["text"]
    async with sessions() as session:
        current = await session.get(Order, identifier)
        assert (current.status, current.gateway_amount, current.invoice_url) == (original_status, 25, invoice_url)
        assert await session.scalar(select(func.count()).select_from(Order)) == 1
        assert await session.scalar(select(func.count()).select_from(GatewayCheckout)) == 0
