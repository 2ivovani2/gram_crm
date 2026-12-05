import importlib.util
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from test_circles import catalog, context, tap

from gramly_partners.circles_bot import sale_offer
from gramly_partners.circles_models import Author, Clip, Customer, Order, Pack
from gramly_partners.models import utcnow

spec = importlib.util.spec_from_file_location("stars_prices",
    Path(__file__).resolve().parents[3] / "ops/partners/apply_stars_prices.py")
prices = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prices)
RATES = {"RUB": "83.24747899", "USD": "0.99882977"}


def test_stars_prices_use_cross_rate_reward_value_and_round_up_once():
    assert [prices.stars_price(rub * 100, RATES, "0.013") for rub in
            (20, 100, 240, 600, 1080, 50, 400, 550)] == [19, 93, 222, 554, 997, 47, 370, 508]
    assert prices.stars_price(130, {"RUB": "1", "USD": "1"}, "0.013") == 100
    for bad in ("0", "NaN", "-1", "Infinity"):
        for rates, star in (({**RATES, "RUB": bad}, "0.013"), (RATES, bad)):
            with pytest.raises(ValueError):
                prices.stars_price(2000, rates, star)
    for bad in (0, -1, 2000.0, True):
        with pytest.raises(ValueError):
            prices.stars_price(bad, RATES, "0.013")


@pytest.mark.asyncio
async def test_repricing_changes_only_catalogue_stars_and_rejects_stale_preview(app):
    sessions, settings, keys = context(app)
    clip_id, author_id, pack_id, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        pack, author, clip = await session.get(Pack, pack_id), await session.get(Author, author_id), await session.get(Clip, clip_id)
        pack.rub_price_cents, pack.stars_price = 2000, 7
        author.price_cents, author.rub_price_cents, author.stars_price = 480, 40000, 13
        author.resale_allowed = True
        author.telegram_username = "test_creator"
        clip.price_cents, clip.rub_price_cents, clip.stars_price = 60, 5000, 20
        user = await session.scalar(select(Customer))
        order = Order(customer_id=user.id, pack_id=pack_id, kind="views", units=10,
            provider="telegram_stars", stars_amount=7, is_test=True, status="pending",
            expires_at=utcnow()+timedelta(hours=1))
        untouched = Pack(kind="reveals", units=1, price_cents=100, stars_price=35, published=True)
        session.add_all([order, untouched])
        await session.flush()
        preview = await prices.update_prices(session, RATES, "0.013")
        assert pack.stars_price == 7
        with pytest.raises(RuntimeError, match="CatalogueChangedSincePreview"):
            await prices.update_prices(session, RATES, "0.013", apply=True, expected={})
        await prices.update_prices(session, RATES, "0.013", apply=True, expected=preview["before"])
        await session.refresh(pack)
        await session.refresh(author)
        await session.refresh(clip)
        assert (pack.stars_price, author.stars_price, clip.stars_price) == (19, 370, 47)
        assert (pack.price_cents, author.price_cents, clip.price_cents) == (750, 480, 60)
        assert (pack.rub_price_cents, author.rub_price_cents, clip.rub_price_cents) == (2000, 40000, 5000)
        assert pack.published and untouched.stars_price == 35
        assert order.stars_amount == 7 and order.status == "pending"
        assert (await prices.update_prices(session, RATES, "0.013"))["before"] != preview["before"]
        assert (await sale_offer(session, "author", author_id, stars=True))[0] == 370
