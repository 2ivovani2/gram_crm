import asyncio
import json
from collections import Counter, defaultdict
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from test_circles import catalog, context, tap

from gramly_partners import circles_bot, circles_payments, circles_trial, media, worker
from gramly_partners.circles_analytics_collect import trial_conversion
from gramly_partners.circles_models import Author, Clip, ClipAccess, Customer, Order, TrialRank
from gramly_partners.models import Media, Outbox, utcnow

pytestmark = pytest.mark.asyncio


async def setup(app):
    sessions, settings, keys = context(app)
    settings.circles_trial_enabled = settings.circles_direct_sales = True
    clip, author, pack, task = await catalog(sessions)
    async with sessions() as session, session.begin():
        await circles_trial.publish_rank(session, True, defaultdict(Counter))
    return sessions, settings, keys, clip, author


async def test_allowance_once_and_ranking_category_author_and_hidden_content(app):
    sessions, settings, keys, first, author = await setup(app)
    async with sessions() as session, session.begin():
        other = Author(name="Other", gender="alt", teaser="", profile="", published=True)
        session.add(other)
        await session.flush()
        session.add_all([Media(id=name, storage_key=name, size_bytes=1, content_type="video/mp4", uploaded_by="test") for name in ("second", "alt", "hidden")])
        await session.flush()
        second = Clip(author_id=author, media_id="second", title="Second", published_at=utcnow())
        alt = Clip(author_id=other.id, media_id="alt", title="Alt", published_at=utcnow())
        hidden = Clip(author_id=author, media_id="hidden", title="Hidden")
        session.add_all([second, alt, hidden])
        await session.flush()
        counts = defaultdict(Counter, {first: Counter(likes=1), second.id: Counter(likes=10), alt.id: Counter(likes=20), hidden.id: Counter(likes=100)})
        await circles_trial.publish_rank(session, True, counts)
    await asyncio.gather(*(tap(sessions, settings, keys, 301) for _ in range(2)))
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        assert user.trial_remaining == 1
        assert (await circles_trial.best_clip(session, user)).id == alt.id
        user.gender = "female"
        assert (await circles_trial.best_clip(session, user)).id == second.id
        assert (await circles_trial.best_clip(session, user, other.id)).id == alt.id
        assert await session.scalar(select(func.count()).select_from(TrialRank)) == 3
    await asyncio.gather(*(tap(sessions, settings, keys, 301, "next") for _ in range(2)))
    async with sessions() as session:
        user = await session.scalar(select(Customer))
        access = (await session.scalars(select(ClipAccess))).one()
        assert user.trial_remaining == 0 and user.views == 0
        assert access.clip_id == second.id and access.access_kind == "trial"
        assert await session.scalar(select(func.count()).select_from(Outbox).where(Outbox.method == "sendVideoNote")) == 1
        payload = {"customer_id": user.id, "circles_clip_id": second.id}
        assert await circles_bot.delivery_media(session, settings, 301, payload) is None
        assert await circles_bot.delivery_media(session, settings, 301, payload, outbox_id=access.trial_outbox_id) is not None
        assert await circles_bot.delivery_media(session, settings, 301, payload, outbox_id=access.trial_outbox_id + 1) is None


async def test_missing_ranking_and_empty_category_never_charge(app):
    sessions, settings, keys, _, _ = await setup(app)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user.gender = "male"
    await tap(sessions, settings, keys, 301, "next")
    async with sessions() as session:
        assert await session.scalar(select(Customer.trial_remaining)) == 1
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 0


async def test_definite_failure_restores_once_unknown_never_restores(app):
    sessions, settings, keys, _, _ = await setup(app)
    await tap(sessions, settings, keys, 301)
    await tap(sessions, settings, keys, 301, "next")
    async with sessions() as session, session.begin():
        row = await session.scalar(select(Outbox).where(Outbox.method == "sendVideoNote"))
        row.status = "unknown"
        await circles_trial.failed(session, row, keys)
        assert await session.scalar(select(Customer.trial_remaining)) == 0
        row.status = "dead"
        await circles_trial.failed(session, row, keys)
        await circles_trial.failed(session, row, keys)
        assert await session.scalar(select(Customer.trial_remaining)) == 1
    await tap(sessions, settings, keys, 301, "next")
    async with sessions() as session:
        assert await session.scalar(select(Customer.trial_remaining)) == 0
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 1


async def test_real_outbox_delivery_offer_reactions_navigation_and_expiry(app, monkeypatch):
    sessions, settings, keys, clip, author = await setup(app)
    settings.circles_analytics_enabled = True
    async with sessions() as session, session.begin():
        row = await session.get(Author, author)
        row.resale_allowed, row.telegram_username, row.price_cents = True, "private_contact", 900
    clock = [utcnow() + timedelta(seconds=1)]
    monkeypatch.setattr(worker, "utcnow", lambda: clock[0])
    monkeypatch.setattr(circles_trial, "utcnow", lambda: clock[0])
    monkeypatch.setattr(media, "download_video", AsyncMock(side_effect=lambda settings, record, file: file.write(b"fixture")))
    calls = []

    async def call(token, method, payload, **kwargs):
        calls.append((method, payload))
        if method in worker.SEND_METHODS:
            return {"message_id": 100 + len(calls), "video_note": {"file_id": "trial-file"}}
        return True

    async def drain():
        for _ in range(50):
            item = await worker.claim(sessions, Outbox, 90)
            if item is None:
                return
            await worker.process_outbox(sessions, settings, SimpleNamespace(call=call), keys, *item)
            clock[0] += timedelta(seconds=2)
        raise AssertionError("Queue not drained")

    async def click(action):
        async with sessions() as session, session.begin():
            user = await session.scalar(select(Customer))
            message = {"chat": {"id": 301, "type": "private"}, "message_id": user.screen["message_id"]}
            callback = {"id": "tap", "from": {"id": 301}, "message": message,
                        "data": f"circles:{action}~{user.screen['version']}"}
            await circles_bot.handle(session, settings, keys, SimpleNamespace(created_at=clock[0]), {"callback_query": callback})
        await drain()

    await tap(sessions, settings, keys, 301)
    await drain()
    await click("next")
    async with sessions() as session:
        access = await session.get(ClipAccess, (1, clip))
        user = await session.scalar(select(Customer))
        assert access.trial_delivered_at is not None
        assert access.trial_expires_at == access.trial_delivered_at + timedelta(seconds=60)
        assert user.screen["trial_video_message_id"] == access.trial_message_id
        assert user.screen["message_id"] != access.trial_message_id
        assert await circles_bot.delivery_media(session, settings, 301, {"customer_id": user.id, "circles_clip_id": clip}, outbox_id=access.trial_outbox_id) is None
        video_id = access.trial_message_id
        assert not any(m == "deleteMessage" and p["message_id"] == video_id for m, p in calls)
    offer = next(p for m, p in calls if m == "sendMessage" and "Понравилось" in p["text"])
    assert "private_contact" not in offer["text"]
    assert f"circles:trialbuy:{author}~" in json.dumps(offer, ensure_ascii=False)
    await click(f"like:{clip}")
    edited = next(p for m, p in reversed(calls) if m == "editMessageReplyMarkup")
    assert any("trialbuy" in b.get("callback_data", "") for r in edited["reply_markup"]["inline_keyboard"] for b in r)
    assert all(b["callback_data"].count("~") == 1 for r in edited["reply_markup"]["inline_keyboard"] for b in r if "callback_data" in b)
    assert not any(m == "deleteMessage" and p["message_id"] == video_id for m, p in calls)
    clock[0] += timedelta(seconds=60)
    await drain()
    assert sum(m == "deleteMessage" and p["message_id"] == video_id for m, p in calls) == 1
    await click("history:0")
    assert sum(m == "sendVideoNote" for m, _ in calls) == 1
    async with sessions() as session:
        assert await session.scalar(select(ClipAccess.reaction)) == 1


async def test_late_delivery_does_not_replace_new_screen_and_is_removed(app):
    sessions, settings, keys, clip, _ = await setup(app)
    await tap(sessions, settings, keys, 301)
    await tap(sessions, settings, keys, 301, "next")
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        access = await session.get(ClipAccess, (user.id, clip))
        user.screen = {"message_id": 500, "version": "new", "pending": {"id": 999}}
        assert await circles_trial.delivered(session, settings, keys, user, clip, access.trial_outbox_id, 501, {})
        assert user.screen["message_id"] == 500
        assert access.trial_offer_outbox_id is None
        cleanup = await session.scalar(select(Outbox).where(Outbox.method == "deleteMessage").order_by(Outbox.id.desc()))
        assert cleanup.due_at <= utcnow()


async def test_purchase_upgrades_trial_without_removing_reaction(app):
    sessions, settings, keys, clip, author = await setup(app)
    await tap(sessions, settings, keys, 301)
    await tap(sessions, settings, keys, 301, "next")
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        access = await session.get(ClipAccess, (user.id, clip))
        access.reaction = 1
        order = Order(customer_id=user.id, kind="author", target_id=author, units=1, price_cents=900,
                      is_test=True, purchase={"clips": [{"id": clip}]}, expires_at=utcnow()+timedelta(hours=1))
        session.add(order)
        await session.flush()
        await circles_payments.fulfill(session, keys, user, order, utcnow(), "test", settings=settings)
        await session.refresh(access)
        assert access.access_kind == "permanent" and access.reaction == 1


async def test_trial_conversion_only_mature_ordered_observed_cohorts():
    now = utcnow()
    start = now - timedelta(days=2)
    def person(ident, first_seen, **firsts):
        return SimpleNamespace(customer_id=ident, first_seen=first_seen, firsts={k:v.isoformat() for k,v in firsts.items()})
    firsts = {k:start+timedelta(seconds=i) for i,k in enumerate(("trial_policy","trial_delivery","trial_offer","trial_cta"))}
    people = [person(1,start,**firsts), person(2,now,trial_policy=now), person(3,start)]
    finance = [SimpleNamespace(customer_id=1, provider="telegram_stars", invoice_created=True, created_at=start+timedelta(seconds=4),
        paid_at=start+timedelta(seconds=5), payment_status="paid", status="paid", usd_cents=0, rub_cents=0, stars=10)]
    result = trial_conversion(people,finance,now)
    assert [r["users"] for r in result[0]["funnel"]] == [1]*6
    assert result[0]["revenue_per_new"]["stars"] == "10"
    assert result[1]["cohort"] == 0 and result[1]["revenue_per_new"]["stars"] is None


@pytest.mark.parametrize("existing", [0, 1, 2, 3])
async def test_existing_allowances_and_permanent_grants_survive(app, existing):
    sessions, settings, keys, clip, _ = await setup(app)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user.trial_remaining, user.views = existing, 17
        session.add(ClipAccess(customer_id=user.id, clip_id=clip))
    await tap(sessions, settings, keys, 301)
    await tap(sessions, settings, keys, 301, f"clip:{clip}")
    async with sessions() as session:
        user = await session.scalar(select(Customer))
        assert (user.trial_remaining, user.views) == (existing, 17)
        assert (await session.get(ClipAccess, (user.id, clip))).access_kind == "permanent"


async def test_paused_trials_do_not_consume_or_fall_back_to_permanent_grant(app):
    sessions, settings, keys, _, _ = await setup(app)
    settings.circles_trial_paused = True
    await tap(sessions, settings, keys, 301)
    await tap(sessions, settings, keys, 301, "next")
    async with sessions() as session:
        assert await session.scalar(select(Customer.trial_remaining)) == 1
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 0


async def test_rank_refresh_rollback_preserves_complete_previous_snapshot(app):
    sessions, _, _, clip, _ = await setup(app)
    async with sessions() as session:
        await session.begin()
        await circles_trial.publish_rank(session, True, defaultdict(Counter, {clip: Counter(likes=9)}))
        await session.rollback()
    async with sessions() as session:
        assert (await session.get(TrialRank, (True, clip))).likes == 0


@pytest.mark.parametrize("bundle,purchased", [(False,False),(True,False),(True,True)])
async def test_offer_fallback_purchase_and_delivery_replay(app, bundle, purchased):
    sessions, settings, keys, clip, author_id = await setup(app)
    await tap(sessions, settings, keys, 301)
    await tap(sessions, settings, keys, 301, "next")
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        author = await session.get(Author, author_id)
        author.resale_allowed, author.telegram_username, author.price_cents = bundle, "private_contact", 900
        if purchased:
            session.add(Order(customer_id=user.id,kind="author",target_id=author_id,units=1,price_cents=900,
                              is_test=True,status="paid",purchase={"clips":[{"id":clip}]},expires_at=utcnow()+timedelta(hours=1)))
            await session.flush()
        access = await session.get(ClipAccess, (user.id,clip))
        metadata = {"version":"trial"}
        assert await circles_trial.delivered(session,settings,keys,user,clip,access.trial_outbox_id,77,metadata)
        assert not await circles_trial.delivered(session,settings,keys,user,clip,access.trial_outbox_id,77,metadata)
        offers = [json.loads(keys.decrypt(r.payload_ciphertext)) for r in await session.scalars(select(Outbox))]
        cards = [p for p in offers if "Понравилось" in p.get("text", "")]
        assert len(cards)==1
        actions=[b.get("callback_data","") for row in cards[0]["reply_markup"]["inline_keyboard"] for b in row]
        assert any("trialbuy" in action for action in actions)==(bundle and not purchased)
        assert any("bought" in action for action in actions)==purchased
        assert "private_contact" not in cards[0]["text"]


async def test_navigation_removes_only_original_trial_message(app):
    from gramly_partners.circles_screen import finish_screen
    sessions, settings, keys, clip, _ = await setup(app)
    await tap(sessions, settings, keys, 301)
    await tap(sessions, settings, keys, 301, "next")
    async with sessions() as session, session.begin():
        user=await session.scalar(select(Customer))
        access=await session.get(ClipAccess,(user.id,clip))
        await circles_trial.delivered(session,settings,keys,user,clip,access.trial_outbox_id,77,{"version":"trial"})
        user.screen={**user.screen,"message_id":78,"kind":"text"}
        await finish_screen(session,keys,user,999,{"version":"next"},78,"text",False)
        cleanups=[json.loads(keys.decrypt(r.payload_ciphertext)) for r in await session.scalars(select(Outbox).where(Outbox.method=="deleteMessage"))]
        assert any(p["message_id"]==77 for p in cleanups)
        assert all(p["message_id"]!=78 for p in cleanups)
        assert "trial_video_message_id" not in user.screen


async def test_paid_feed_can_open_trial_again_and_keep_it_permanently(app):
    sessions, settings, keys, clip, _ = await setup(app)
    await tap(sessions, settings, keys, 301)
    await tap(sessions, settings, keys, 301, "next")
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user.views, user.screen = 1, {"reply_keyboard_removed": True}
        access = await session.get(ClipAccess, (user.id, clip))
        access.trial_delivered_at, access.reaction = utcnow(), 1
        row = await session.get(Outbox, access.trial_outbox_id)
        row.status = "sent"
    await tap(sessions, settings, keys, 301, "next")
    async with sessions() as session:
        user = await session.scalar(select(Customer))
        access = await session.get(ClipAccess, (user.id, clip))
        assert (user.views, user.trial_remaining) == (0, 0)
        assert access.access_kind == "permanent" and access.reaction == 1
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 1
        assert await session.scalar(select(func.count()).select_from(Outbox).where(Outbox.method == "sendVideoNote")) == 2


async def test_failed_trial_restores_allowance_even_after_concurrent_purchase(app):
    sessions, settings, keys, clip, _ = await setup(app)
    await tap(sessions, settings, keys, 301)
    await tap(sessions, settings, keys, 301, "next")
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        access = await session.get(ClipAccess, (user.id, clip))
        access.access_kind = "permanent"
        row = await session.get(Outbox, access.trial_outbox_id)
        row.status = "dead"
        await circles_trial.failed(session, row, keys)
        await circles_trial.failed(session, row, keys)
        assert user.trial_remaining == 1 and user.views == 0
        assert access.access_kind == "permanent"


async def test_rollout_old_flag_cannot_make_prepared_trial_permanent(app):
    sessions, settings, keys, _, _ = await setup(app)
    await tap(sessions, settings, keys, 301)
    settings.circles_trial_enabled = False
    await tap(sessions, settings, keys, 301, "next")
    async with sessions() as session:
        assert await session.scalar(select(Customer.trial_remaining)) == 1
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 0
