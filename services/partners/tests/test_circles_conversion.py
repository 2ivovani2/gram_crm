import asyncio
import json
from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_circles import catalog, context, tap

from gramly_partners import circles_bot, circles_notices, circles_trial
from gramly_partners.circles_analytics_collect import conversion_results
from gramly_partners.circles_models import Author, Clip, Customer, NoticeConfig, Order, Pack, TrialRank
from gramly_partners.maintenance import ReportSnapshot
from gramly_partners.models import Media, Outbox, utcnow

pytestmark = pytest.mark.asyncio


async def setup(app):
    sessions, settings, keys = context(app)
    settings.circles_conversion_enabled = settings.circles_trial_enabled = settings.circles_direct_sales = True
    clip, author, pack, _ = await catalog(sessions)
    return sessions, settings, keys, clip, author, pack


async def test_quality_uses_negative_reactions_smoothing_ties_and_legacy_fallback(app):
    sessions, settings, keys, first, author, _ = await setup(app)
    async with sessions() as session, session.begin():
        session.add_all([Media(id=n,storage_key=n,size_bytes=1,content_type="video/mp4",uploaded_by="test") for n in ("second", "third")])
        await session.flush()
        second = Clip(author_id=author, media_id="second", title="Second", published_at=utcnow())
        third = Clip(author_id=author, media_id="third", title="Third", published_at=utcnow())
        session.add_all([second, third])
        await session.flush()
        counts = defaultdict(Counter, {first: Counter(likes=96, dislikes=149), second.id: Counter(likes=5, dislikes=2)})
        await circles_trial.publish_rank(session, True, counts)
        user = await circles_bot.customer(session, {"id": 301}, True, utcnow(), "", keyring=keys, direct=True)
        assert (await circles_trial.best_clip(session, user)).id == second.id
        rank = await session.get(TrialRank, (True, first))
        assert rank.quality == (Decimal(98) / Decimal(249)).quantize(Decimal("1e-18"))
        assert rank.reactions == 245
        # Equal rates prefer more evidence, then stable ID; no per-view reaction scan.
        counts = defaultdict(Counter, {first: Counter(likes=2, dislikes=2)})
        await circles_trial.publish_rank(session, True, counts)
        assert (await circles_trial.best_clip(session, user)).id == first
        # An old collector snapshot cannot be mistaken for a new quality ranking.
        snapshot = await session.get(ReportSnapshot, circles_trial.rank_key(True))
        snapshot.payload = {"clips": 3}
        rank.likes = 0
        (await session.get(TrialRank, (True, third.id))).likes = 100
        assert (await circles_trial.best_clip(session, user)).id == third.id


async def test_payment_method_order_shared_by_all_product_types(app, monkeypatch):
    sessions, settings, keys, *_ = await setup(app)
    settings.circles_direct_checkout_enabled = settings.circles_stars_checkout_enabled = True
    settings.telegram_test_environment = True
    monkeypatch.setattr("gramly_gateways.runtime.available", lambda settings, method: True)
    async with sessions() as session:
        session.info["circles_screen"] = {"settings": settings}
        for kind in ("views", "clip", "author"):
            rows = circles_bot.method_rows(session, kind, 1, {"stars": 7, "crypto": 25, "rub": 1000})
            methods = [row[0][1].split(":")[2] for row in rows]
            assert methods[:3] == ["sbp", "stars", "crypto"]
            assert "cashcrypto" not in methods and "stripe" not in methods
        rows = circles_bot.method_rows(session, "views", 1, {"stars": 7, "crypto": 25, "rub": None})
        assert rows[0][0][0] == "Telegram Stars"


async def test_new_customer_policy_and_trial_primary_cta(app):
    sessions, settings, keys, clip, author, _ = await setup(app)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user.trial_remaining = 0
        owner = await session.get(Author, author)
        owner.price_cents, owner.resale_allowed, owner.telegram_username = 100, True, "test_author"
        from gramly_partners.circles_models import ClipAccess
        session.add(ClipAccess(customer_id=user.id, clip_id=clip, access_kind="trial", trial_outbox_id=1))
        user.screen = {"pending": {"id": 1}}
        assert await circles_trial.delivered(session, settings, keys, user, clip, 1, 99, {"version": "trial-test"})
    async with sessions() as session:
        row = await session.scalar(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id.desc()))
        payload = json.loads(keys.decrypt(row.payload_ciphertext))
        assert "Выбери пакет просмотров" in payload["text"]
        buttons = payload["reply_markup"]["inline_keyboard"]
        assert buttons[0][0]["text"].endswith("Хочу ещё · выбрать просмотры")
        assert f"trialviews:{author}" in buttons[0][0]["callback_data"]
        assert "Все кружки автора" in buttons[1][0]["text"]


async def test_marketing_reservation_two_replicas_24h_and_old_queue(app, monkeypatch):
    sessions, settings, keys, *_ = await setup(app)
    start = utcnow()
    await tap(sessions, settings, keys, 301, at=start)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user.trial_remaining = 0
        user.idle_due = start + timedelta(minutes=2)
        session.add(NoticeConfig(id=1, enabled=True, interval_hours=4, message="Old daily"))
    now = start + timedelta(minutes=2)
    monkeypatch.setattr(circles_notices, "utcnow", lambda: now)
    assert await circles_notices.tick(sessions, settings, keys)
    async with sessions() as session:
        assert await session.scalar(select(Customer.idle_due)) == start + timedelta(minutes=30)
        assert not await session.scalar(select(Outbox.id).where(Outbox.circles_notice))
    now = start + timedelta(minutes=30)
    assert sum(await asyncio.gather(*(circles_notices.tick(sessions, settings, keys) for _ in range(2)))) == 1
    async with sessions() as session:
        row = await session.scalar(select(Outbox).where(Outbox.circles_notice))
        payload = json.loads(keys.decrypt(row.payload_ciphertext))
        metadata = payload["_circles_notice"]
        assert metadata["target"] == "notice:views"
        assert await circles_notices.eligible(session, settings, row, metadata)
        assert not await circles_notices.eligible(session, settings, row, {**metadata, "policy": 1})
        assert not await circles_notices.eligible(session, settings, row, {**metadata, "kind": "daily"})
        user = await session.scalar(select(Customer))
        user.views = 10
        assert not await circles_notices.eligible(session, settings, row, metadata)
        user.views = 0
        user.opted_in = False
        assert not await circles_notices.eligible(session, settings, row, metadata)
    # A new interaction after the first notice does not reset its rolling daily limit.
    await tap(sessions, settings, keys, 301, at=now + timedelta(minutes=1))
    now += timedelta(minutes=31)
    assert await circles_notices.tick(sessions, settings, keys)
    async with sessions() as session:
        rows = list(await session.scalars(select(Outbox).where(Outbox.circles_notice)))
        assert len(rows) == 1
        assert await session.scalar(select(Customer.marketing_reserved_at)) == start + timedelta(minutes=30)


async def test_conversion_all_payment_paths_maturity_refunds_and_old_users():
    now = utcnow()
    start = now - timedelta(days=8)
    def person(ident, at, **events):
        return SimpleNamespace(customer_id=ident, first_seen=at, firsts={k:v.isoformat() for k,v in events.items()})
    people = [person(1, start, conversion_v2=start, trial_views_cta=start+timedelta(minutes=1)),
              person(2, start, conversion_v2=start), person(3, now, conversion_v2=now), person(4, start)]
    def paid(ident, hours, state="paid", provider="telegram_stars"):
        return SimpleNamespace(customer_id=ident, provider=provider, created_at=start+timedelta(hours=hours),
            paid_at=start+timedelta(hours=hours), invoice_created=True, payment_status=state, status=state,
            usd_cents=0, rub_cents=0, stars=7)
    result = conversion_results(people, [paid(1, 1), paid(1, 48), paid(2, 2, "refunded"), paid(4, 1),
                                       paid(2, 4, provider="manual_sbp")], now)
    day, week = result["cohorts"]
    assert day["purchase_conversion"] == {"numerator": 2, "denominator": 2, "percent": 100.0}
    assert day["cohort"] == 2 and day["immature"] == 1
    assert day["revenue_per_new"]["stars"] == "3.5"
    assert day["refunded_orders"] == 1
    assert week["repeat_purchase_conversion"]["numerator"] == 1
    assert week["revenue_per_new"]["stars"] == "7"
    assert next(s for s in day["stages"] if s["key"] == "trial_cta")["users"] == 0
    empty = conversion_results([person(1, now, conversion_v2=now)], [], now)["cohorts"][0]
    assert empty["purchase_conversion"]["percent"] is None


async def test_price_grid_dry_run_and_existing_invoice_snapshot(app):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("conversion_prices", Path(__file__).resolve().parents[3] / "ops/partners/apply_conversion_prices.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sessions, settings, keys, _, _, pack_id = await setup(app)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        (await session.get(Pack, pack_id)).stars_price = 25
        session.add_all([Pack(kind="views", units=units, stars_price=price, price_cents=100, published=True)
                         for units, price in [(20, 13), (100, 70), (1000, 1100)]])
        order = Order(customer_id=user.id, pack_id=pack_id, kind="views", units=10, provider="telegram_stars",
                      stars_amount=25, is_test=True, status="pending", expires_at=utcnow()+timedelta(hours=1))
        session.add(order)
        await session.flush()
        await module.update_prices(session)
        assert (await session.get(Pack, pack_id)).stars_price == 25
        await module.update_prices(session, apply=True)
        assert {p.units:p.stars_price for p in await session.scalars(select(Pack))} == module.PRICES
        assert order.stars_amount == 25 and order.units == 10


async def test_marketing_unknown_delivery_retains_reservation_and_next_day_can_send(app, monkeypatch):
    sessions, settings, keys, *_ = await setup(app)
    start = utcnow()
    await tap(sessions, settings, keys, 301, at=start)
    now = start + timedelta(minutes=30)
    monkeypatch.setattr(circles_notices, "utcnow", lambda: now)
    assert await circles_notices.tick(sessions, settings, keys)
    async with sessions() as session, session.begin():
        row = await session.scalar(select(Outbox).where(Outbox.circles_notice))
        row.status = "unknown"
    await tap(sessions, settings, keys, 301, at=start + timedelta(hours=23))
    now = start + timedelta(hours=23, minutes=30)
    assert await circles_notices.tick(sessions, settings, keys)
    await tap(sessions, settings, keys, 301, at=start + timedelta(hours=24, minutes=1))
    now = start + timedelta(hours=24, minutes=31)
    assert await circles_notices.tick(sessions, settings, keys)
    async with sessions() as session:
        rows = list(await session.scalars(select(Outbox).where(Outbox.circles_notice)))
        assert len(rows) == 2


async def test_marketing_enqueue_rollback_does_not_lose_due_notice(app, monkeypatch):
    sessions, settings, keys, *_ = await setup(app)
    start = utcnow()
    await tap(sessions, settings, keys, 301, at=start)
    now = start + timedelta(minutes=30)
    monkeypatch.setattr(circles_notices, "utcnow", lambda: now)
    original = circles_notices.enqueue
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic_queue_failure")
    monkeypatch.setattr(circles_notices, "enqueue", fail)
    with pytest.raises(RuntimeError, match="synthetic_queue_failure"):
        await circles_notices.tick(sessions, settings, keys)
    async with sessions() as session:
        user = await session.scalar(select(Customer))
        assert user.marketing_reserved_at is None and user.idle_due == now
    monkeypatch.setattr(circles_notices, "enqueue", original)
    assert await circles_notices.tick(sessions, settings, keys)
