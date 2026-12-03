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
