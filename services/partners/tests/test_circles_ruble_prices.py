import importlib.util
import json
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from test_circles import catalog, context, tap

from gramly_partners import circles_bot
from gramly_partners.circles_models import Author, Clip, Customer, Order, Pack
from gramly_partners.models import Outbox, utcnow

spec = importlib.util.spec_from_file_location("ruble_prices",
    Path(__file__).resolve().parents[3] / "ops/partners/apply_ruble_prices.py")
prices = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prices)
RATES = {"RUB": "82.70417869", "USD": "0.99812272"}


def test_currency_cross_rate_and_no_extra_discount():
    assert {units: prices.usd_cents(rub, RATES) for units, rub in prices.PRICES.items()} == {
        10: 24, 50: 121, 150: 290, 500: 724, 900: 1303}
    assert prices.usd_cents(5000, RATES) == 60
    assert prices.usd_cents(50000, RATES) == 603
    for bad in ("0", "NaN", "-1", "Infinity"):
        with pytest.raises(ValueError):
            prices.usd_cents(2000, {**RATES, "RUB": bad})


@pytest.mark.asyncio
async def test_new_grid_preserves_invoices_stars_and_other_products(app):
    sessions, settings, keys = context(app)
    clip_id, author_id, pack_id, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        author = await session.get(Author, author_id)
        author.price_cents, author.rub_price_cents = 900, 74000
        clip = await session.get(Clip, clip_id)
        clip.price_cents, clip.rub_price_cents = 30, 2500
        (await session.get(Pack, pack_id)).stars_price = 7
        session.add_all([Pack(kind="views", units=20, price_cents=25, stars_price=13, published=True),
            Pack(kind="reveals", units=1, price_cents=100, published=True)])
        order = Order(customer_id=user.id, pack_id=pack_id, kind="views", units=10,
            provider="crypto_pay", price_cents=750, is_test=True, status="pending",
            expires_at=utcnow() + timedelta(hours=1))
        session.add(order)
        await session.flush()
        preview = await prices.update_prices(session, RATES)
        assert (await session.get(Pack, pack_id)).price_cents == 750
        with pytest.raises(RuntimeError, match="CatalogueChangedSincePreview"):
            await prices.update_prices(session, RATES, apply=True, expected={})
        await prices.update_prices(session, RATES, apply=True, expected=preview["before"])
        packs = list(await session.scalars(select(Pack).where(Pack.kind == "views")))
        assert {p.units: p.rub_price_cents for p in packs if p.published} == prices.PRICES
        assert {p.units: p.stars_price for p in packs if p.units in (10, 20)} == {10: 7, 20: 13}
        assert not next(p for p in packs if p.units == 20).published
        assert (await session.scalar(select(Pack).where(Pack.kind == "reveals"))).price_cents == 100
        assert (author.price_cents, author.rub_price_cents) == (603, 50000)
        assert (clip.price_cents, clip.rub_price_cents) == (60, 5000)
        assert order.price_cents == 750 and order.units == 10 and order.status == "pending"
        second = await prices.update_prices(session, RATES)
        await prices.update_prices(session, RATES, apply=True, expected=second["before"])
        assert len(list(await session.scalars(select(Pack).where(Pack.kind == "views")))) == 6


@pytest.mark.asyncio
async def test_every_payment_method_shows_fixed_discount_labels_without_changing_quote(app, monkeypatch):
    sessions, settings, keys = context(app)
    settings.circles_direct_sales = settings.circles_direct_checkout_enabled = True
    settings.circles_stars_offers_enabled = False
    settings.circles_conversion_enabled = True
    await catalog(sessions)
    monkeypatch.setattr("gramly_gateways.runtime.available", lambda *args: True)
    async with sessions() as session, session.begin():
        preview = await prices.update_prices(session, RATES)
        await prices.update_prices(session, RATES, apply=True, expected=preview["before"])
    await tap(sessions, settings, keys, 301)
    for method in ("sbp", "card", "crypto", "cashcrypto", "stripe"):
        await tap(sessions, settings, keys, 301, f"method:views:{method}:0")
    async with sessions() as session:
        messages = [json.loads(keys.decrypt(row.payload_ciphertext)) for row in await session.scalars(
            select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id))]
        for method, message in zip(("sbp", "card", "crypto", "cashcrypto", "stripe"), messages[-5:], strict=True):
            buttons = message["reply_markup"]["inline_keyboard"]
            offers = [b["text"] for row in buttons for b in row if "просмотров ·" in b["text"]]
            assert len(offers) == (4 if method in {"card", "cashcrypto", "stripe"} else 5)
            assert sum("−20%" in text for text in offers) == 1
            assert sum("−40%" in text for text in offers) == 2
            assert any("240.00 ₽ · −20%" in text for text in offers) if method in {"sbp", "card"} else any(
                "2.90 USD · −20%" in text for text in offers)
        session.info["circles_screen"] = {"settings": settings}
        assert not any("stars" in button[1] for row in circles_bot.method_rows(session, "views", 0,
            {"stars": 7, "crypto": 24, "rub": 2000}) for button in row)


@pytest.mark.asyncio
async def test_old_card_button_below_minimum_cannot_enqueue_invoice(app, monkeypatch):
    from gramly_partners.circles_gateways import button, offer
    sessions, settings, keys = context(app)
    settings.circles_direct_sales = settings.circles_direct_checkout_enabled = True
    settings.gateway_test = settings.telegram_test_environment = True
    _, _, pack_id, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    monkeypatch.setattr("gramly_partners.circles_gateways.available", lambda *args: True)
    async with sessions() as session, session.begin():
        (await session.get(Pack, pack_id)).rub_price_cents = 2000
        quote = await offer(session, "views", pack_id, "card")
        (await session.scalar(select(Customer))).screen = {"message_id": 17, "version": "old-card"}
        callback = button("card", "views", pack_id, quote) + "~old-card"
    await tap(sessions, settings, keys, 301, callback)
    async with sessions() as session:
        assert await session.scalar(select(Order.id)) is None
        row = await session.scalar(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id.desc()))
        assert "50.00 ₽" in json.loads(keys.decrypt(row.payload_ciphertext))["text"]


@pytest.mark.asyncio
async def test_author_reduction_updates_promotion_and_preserves_invoices_and_other_prices(app, client):
    from test_circles_promotions import PREFIX, setup
    from test_team import admin_headers

    from gramly_partners.circles_admin import router

    app.include_router(router)
    sessions, settings, keys, author_id, _ = await setup(app)
    mapping = {50000: 40000, 70000: 55000}
    async with sessions() as session, session.begin():
        authors = list(await session.scalars(select(Author).order_by(Author.id)))
        authors[1].rub_price_cents = 70000
        for author in authors:
            author.stars_price = 13
        user = await session.scalar(select(Customer))
        order = Order(customer_id=user.id, kind="author", target_id=author_id, units=1,
            purchase={"title": "Existing invoice", "promotion": {"version": 1}}, provider="hosted",
            gateway_amount=50000, gateway_currency="RUB", gateway_method="sbp", is_test=False,
            status="pending", expires_at=utcnow()+timedelta(hours=1))
        session.add(order)
        await session.flush()
        preview = await prices.update_author_prices(session, mapping, RATES)
        assert authors[0].rub_price_cents == 50000
        with pytest.raises(RuntimeError, match="CatalogueChangedSincePreview"):
            await prices.update_author_prices(session, mapping, RATES, apply=True, expected=[])
        await prices.update_author_prices(session, mapping, RATES, apply=True, expected=preview["before"])
        assert [(a.rub_price_cents, a.price_cents, a.stars_price) for a in authors] == [
            (40000, prices.usd_cents(40000, RATES), 13),
            (55000, prices.usd_cents(55000, RATES), 13), (74500, 900, 13)]
        for a in authors[:2]:
            assert (await circles_bot.sale_offer(session, "author", a.id, rubles=True, user=user))[0] == a.rub_price_cents
            assert (await circles_bot.sale_offer(session, "author", a.id, user=user))[0] == a.price_cents
        assert order.gateway_amount == 50000 and order.status == "pending"
        assert order.purchase == {"title": "Existing invoice", "promotion": {"version": 1}}
        assert len((await prices.update_author_prices(session, mapping, RATES))["before"]) == 0
        assert await session.scalar(select(Pack.id)) is not None
    response = await client.get(PREFIX+"/catalogue", headers=admin_headers())
    assert response.status_code == 200
    assert {a["rub_price_cents"] for a in response.json()["items"]} == {40000, 55000, 74500}
    await tap(sessions, settings, keys, 301, "promotion:0")
    async with sessions() as session:
        row = await session.scalar(select(Outbox).where(Outbox.method=="sendMessage").order_by(Outbox.id.desc()))
        message = json.loads(keys.decrypt(row.payload_ciphertext))
        buttons = [b["text"] for group in message["reply_markup"]["inline_keyboard"] for b in group]
        for price in ("400.00 ₽", "550.00 ₽", "745.00 ₽"):
            assert any(price in button for button in buttons)


@pytest.mark.asyncio
@pytest.mark.parametrize("mapping", [{}, {50000: 0}, {50000: 60000}, {50000: 400.0}])
async def test_author_reduction_rejects_invalid_mapping_before_sql(mapping):
    with pytest.raises(ValueError, match="InvalidAuthorPriceReduction"):
        await prices.update_author_prices(None, mapping, RATES)
