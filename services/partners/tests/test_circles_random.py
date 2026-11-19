import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, update
from test_circles import catalog, context, tap
from test_team import admin_headers

from gramly_partners import circles_random, media, worker
from gramly_partners.circles_admin import router
from gramly_partners.circles_models import Clip, ClipAccess, Customer, Order, RandomSpin
from gramly_partners.models import Outbox, utcnow
from gramly_partners.telegram import TelegramError, plain_payload

pytestmark = pytest.mark.asyncio


async def setup(app, views=1, trial=3):
    sessions, settings, keys = context(app)
    settings.circles_direct_sales = settings.circles_random_enabled = True
    clip, author, pack, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user.views, user.trial_remaining = views, trial
        return sessions, settings, keys, user.id, clip, pack


async def confirm(sessions, settings, keys, actor=301):
    await tap(sessions, settings, keys, actor, "random")
    async with sessions() as session:
        return (await session.scalar(select(Customer).where(Customer.telegram_id == actor))).screen.get("random_confirm")


async def latest(session, keys):
    row = await session.scalar(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id.desc()).limit(1))
    return json.loads(keys.decrypt(row.payload_ciphertext))


async def test_random_menu_confirmation_duplicate_clicks_and_free_history(app):
    sessions, settings, keys, user_id, clip, _ = await setup(app)
    async with sessions() as session:
        welcome = await latest(session, keys)
        button = welcome["reply_markup"]["inline_keyboard"][1][0]
        assert button["text"] == "Случайный кружок" and button["icon_custom_emoji_id"]
        assert plain_payload(button)["text"] == "🎰 Случайный кружок"
    ticket = await confirm(sessions, settings, keys)
    await asyncio.gather(*(tap(sessions, settings, keys, 301, f"spin:{ticket}") for _ in range(2)))
    async with sessions() as session:
        user = await session.get(Customer, user_id)
        assert (user.views, user.trial_remaining) == (0, 3)
        assert await session.scalar(select(func.count()).select_from(RandomSpin)) == 1
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 1
        assert await session.scalar(select(func.count()).select_from(Outbox).where(Outbox.method == "sendDice")) == 1
    await tap(sessions, settings, keys, 301, f"clip:{clip}")
    async with sessions() as session:
        assert (await session.get(Customer, user_id)).views == 0
        row = await session.scalar(select(Outbox).where(Outbox.method == "sendVideoNote"))
        assert "Крутить ещё" in json.dumps(json.loads(keys.decrypt(row.payload_ciphertext)), ensure_ascii=False)


async def test_zero_balance_trial_does_not_pay_and_cancel_clears_return(app):
    sessions, settings, keys, user, _, _ = await setup(app, views=0)
    assert await confirm(sessions, settings, keys) is None
    async with sessions() as session:
        row = await session.get(Customer, user)
        assert row.screen["random_return"] and row.trial_remaining == 3
        assert "Для случайного кружка нужен 1 просмотр" in (await latest(session, keys))["text"]
        assert await session.scalar(select(func.count()).select_from(RandomSpin)) == 0
    await tap(sessions, settings, keys, 301, "menu")
    async with sessions() as session:
        assert not (await session.get(Customer, user)).screen["random_return"]
    async with sessions() as session, session.begin():
        (await session.get(Customer, user)).views = 1
    ticket = await confirm(sessions, settings, keys)
    await tap(sessions, settings, keys, 301, "randomcancel")
    await tap(sessions, settings, keys, 301, f"spin:{ticket}")
    async with sessions() as session:
        assert (await session.get(Customer, user)).views == 1
        assert await session.scalar(select(func.count()).select_from(RandomSpin)) == 0


async def test_random_ignores_category_and_excludes_opened_and_hidden(app):
    sessions, settings, keys, user, clip, _ = await setup(app)
    async with sessions() as session, session.begin():
        customer = await session.get(Customer, user)
        customer.gender = "male"
    ticket = await confirm(sessions, settings, keys)
    await tap(sessions, settings, keys, 301, f"spin:{ticket}")
    async with sessions() as session, session.begin():
        spin = await session.scalar(select(RandomSpin))
        assert spin.clip_id == clip
        spin.stage = "done"
        (await session.get(Customer, user)).views = 2
    assert await confirm(sessions, settings, keys) is None
    async with sessions() as session:
        assert "уже открыли все" in (await latest(session, keys))["text"]
        assert (await session.get(Customer, user)).views == 2
    async with sessions() as session, session.begin():
        await session.delete(await session.get(ClipAccess, (user, clip)))
        (await session.get(Clip, clip)).archived_at = utcnow()
    assert await confirm(sessions, settings, keys) is None


@pytest.mark.parametrize("dice_status", ["sent", "dead", "unknown"])
async def test_durable_stages_wait_for_ack_and_recover_without_reroll(app, monkeypatch, dice_status):
    sessions, settings, keys, user, clip, _ = await setup(app)
    ticket = await confirm(sessions, settings, keys)
    await tap(sessions, settings, keys, 301, f"spin:{ticket}")
    settings.circles_random_enabled = False  # Disabling new starts must keep draining accepted operations.
    assert not await circles_random.tick(sessions, settings, keys)
    at = utcnow()
    async with sessions() as session, session.begin():
        spin = await session.get(RandomSpin, ticket)
        dice = await session.get(Outbox, spin.dice_outbox_id)
        dice.status, dice.sent_at = dice_status, at if dice_status == "sent" else None
    monkeypatch.setattr(circles_random, "utcnow", lambda: at)
    await asyncio.gather(*(circles_random.tick(sessions, settings, keys) for _ in range(2)))
    async with sessions() as session, session.begin():
        spin = await session.get(RandomSpin, ticket)
        assert spin.stage == "text"
        text = await session.get(Outbox, spin.text_outbox_id)
        assert text.due_at == at + timedelta(seconds=0 if dice_status == "dead" else 4)
        assert json.loads(keys.decrypt(text.payload_ciphertext))["text"] == "Ваш случайный кружок готов"
        assert await session.scalar(select(func.count()).select_from(Outbox).where(Outbox.method == "sendDice")) == 1
    assert not await circles_random.tick(sessions, settings, keys)
    async with sessions() as session, session.begin():
        text = await session.get(Outbox, spin.text_outbox_id)
        text.status = "unknown"  # Missing cosmetic text must not lose the video.
    assert await circles_random.tick(sessions, settings, keys)
    async with sessions() as session, session.begin():
        spin = await session.get(RandomSpin, ticket)
        video = await session.get(Outbox, spin.video_outbox_id)
        assert spin.stage == "video" and video.method == "sendVideoNote"
        assert json.loads(keys.decrypt(video.payload_ciphertext))["circles_clip_id"] == clip
        video.status = "unknown"
    assert await circles_random.tick(sessions, settings, keys)
    async with sessions() as session:
        assert (await session.get(RandomSpin, ticket)).stage == "unknown"
        assert (await session.get(Customer, user)).views == 0
        assert await session.get(ClipAccess, (user, clip))


async def test_topup_and_manual_sbp_grant_offer_return_without_spending(app, client):
    from gramly_partners.circles_payments import fulfill
    sessions, settings, keys, user, _, pack = await setup(app, views=0)
    settings.telegram_test_environment = True
    await confirm(sessions, settings, keys)
    app.include_router(router)
    response = await client.post(f"/api/admin/v1/partners/circles/customers/{user}/grants",
        headers=admin_headers(), json={"is_test":True,"units":20,"reason":"СБП подтверждена"})
    assert response.status_code == 200
    async with sessions() as session, session.begin():
        receipt = await session.get(Outbox, response.json()["notification_id"])
        assert "circles:notice:random" in keys.decrypt(receipt.payload_ciphertext)
        row = await session.get(Customer, user)
        order = Order(customer_id=user, pack_id=pack, kind="views", units=10, provider="telegram_stars",
                      stars_amount=35, is_test=True, expires_at=utcnow())
        session.add(order)
        await session.flush()
        await fulfill(session, keys, row, order, utcnow(), "charge", settings=settings)
    async with sessions() as session:
        assert "circles:notice:random" in json.dumps((await latest(session, keys))["reply_markup"])
        assert (await session.get(Customer, user)).views == 30
        assert await session.scalar(select(func.count()).select_from(RandomSpin)) == 0


async def test_actual_worker_pipeline_does_not_sleep_or_block_another_chat(app, monkeypatch):
    sessions, settings, keys, user, _, _ = await setup(app)
    ticket = await confirm(sessions, settings, keys)
    await tap(sessions, settings, keys, 301, f"spin:{ticket}")
    clock = [utcnow() + timedelta(seconds=1)]
    monkeypatch.setattr(worker, "utcnow", lambda: clock[0])
    monkeypatch.setattr(circles_random, "utcnow", lambda: clock[0])
    download = AsyncMock(side_effect=lambda settings, record, file: file.write(b"fixture"))
    monkeypatch.setattr(media, "download_video", download)
    calls = []

    async def call(token, method, payload, **kwargs):
        calls.append((method, payload, clock[0]))
        assert not any(key.startswith("_") for key in payload)
        if method in worker.SEND_METHODS:
            return {"message_id":100+len(calls), "video_note":{"file_id":"fixture-random-file"}}
        return True

    telegram = SimpleNamespace(call=call)

    async def drain():
        for _ in range(100):
            item = await worker.claim(sessions, Outbox, 90)
            if item is None:
                return
            await worker.process_outbox(sessions, settings, telegram, keys, *item)
            clock[0] += timedelta(seconds=1)
        raise AssertionError("Queue failed to drain")

    await drain()
    assert sum(method == "sendDice" for method, _, _ in calls) == 1
    assert await circles_random.tick(sessions, settings, keys)
    async with sessions() as session:
        spin = await session.get(RandomSpin, ticket)
        reveal = spin.reveal_at
        assert reveal == next(at for method, _, at in calls if method == "sendDice") + timedelta(seconds=4)
    clock[0] = reveal - timedelta(seconds=2)
    await tap(sessions, settings, keys, 302)
    await drain()
    assert any(payload.get("chat_id") == 302 and method == "sendMessage" for method, payload, _ in calls)
    assert not any(method == "sendVideoNote" for method, _, _ in calls)
    clock[0] = max(clock[0], reveal)
    await drain()
    assert await circles_random.tick(sessions, settings, keys)
    await drain()
    assert await circles_random.tick(sessions, settings, keys)
    async with sessions() as session:
        assert (await session.get(RandomSpin, ticket)).stage == "done"
        assert (await session.get(Customer, user)).views == 0
    assert sum(method == "sendVideoNote" for method, _, _ in calls) == 1
    assert download.await_count == 1
    text_at = next(at for method, payload, at in calls if payload.get("text") == "Ваш случайный кружок готов")
    assert text_at >= reveal
    dice_message = 100 + next(i for i, (method, _, _) in enumerate(calls,1) if method == "sendDice")
    assert not any(method == "deleteMessage" and payload.get("message_id") == dice_message for method,payload,_ in calls)


async def test_expired_dice_lease_becomes_unknown_and_is_never_resent(app):
    sessions, settings, keys, _, _, _ = await setup(app)
    ticket = await confirm(sessions, settings, keys)
    await tap(sessions, settings, keys, 301, f"spin:{ticket}")
    async with sessions() as session, session.begin():
        spin = await session.get(RandomSpin, ticket)
        row = await session.get(Outbox, spin.dice_outbox_id)
        row.status, row.lease_token, row.lease_until = "processing", "crashed", utcnow()-timedelta(seconds=1)
    await worker.claim(sessions, Outbox, 90, lane="reply")
    async with sessions() as session:
        assert (await session.get(Outbox, spin.dice_outbox_id)).status == "unknown"
    assert await circles_random.tick(sessions, settings, keys)
    async with sessions() as session:
        assert (await session.get(RandomSpin, ticket)).stage == "text"
        assert await session.scalar(select(func.count()).select_from(Outbox).where(Outbox.method == "sendDice")) == 1


async def test_disabled_and_stale_callback_never_spend(app):
    sessions, settings, keys, user, _, _ = await setup(app)
    ticket = await confirm(sessions, settings, keys)
    async with sessions() as session, session.begin():
        row = await session.get(Customer, user)
        row.screen = {**row.screen,"message_id":17,"version":"current","pending":{}}
    await tap(sessions, settings, keys, 301, f"spin:{ticket}~old")
    settings.circles_random_enabled = False
    await tap(sessions, settings, keys, 301, f"spin:{ticket}~current")
    async with sessions() as session:
        assert (await session.get(Customer, user)).views == 1
        assert await session.scalar(select(func.count()).select_from(RandomSpin)) == 0


@pytest.mark.parametrize("ambiguous", [True, False])
async def test_real_dice_send_failure_advances_to_result_without_retry(app, ambiguous):
    sessions, settings, keys, _, _, _ = await setup(app)
    ticket = await confirm(sessions, settings, keys)
    await tap(sessions, settings, keys, 301, f"spin:{ticket}")
    async with sessions() as session, session.begin():
        spin = await session.get(RandomSpin, ticket)
        await session.execute(update(Outbox).where(Outbox.id != spin.dice_outbox_id).values(status="cancelled"))
    telegram = SimpleNamespace(call=AsyncMock(side_effect=TelegramError("telegram_transport" if ambiguous else "telegram_rejected", ambiguous=ambiguous)))
    item = await worker.claim(sessions, Outbox, 90, lane="reply")
    with pytest.raises(TelegramError) as caught:
        await worker.process_outbox(sessions, settings, telegram, keys, *item)
    await worker.retry(sessions, Outbox, *item, caught.value, settings, keys)
    assert await circles_random.tick(sessions, settings, keys)
    assert telegram.call.await_count == 1
    async with sessions() as session:
        assert (await session.get(RandomSpin, ticket)).stage == "text"
        assert (await session.get(Outbox, spin.dice_outbox_id)).status == ("unknown" if ambiguous else "dead")


async def test_confirmation_rechecks_balance_and_unopened_inventory(app):
    sessions, settings, keys, user, clip, _ = await setup(app)
    ticket = await confirm(sessions, settings, keys)
    async with sessions() as session, session.begin():
        (await session.get(Customer, user)).views = 0
    await tap(sessions, settings, keys, 301, f"spin:{ticket}")
    async with sessions() as session, session.begin():
        row = await session.get(Customer, user)
        assert row.screen["random_return"]
        row.views = 1
    ticket = await confirm(sessions, settings, keys)
    async with sessions() as session, session.begin():
        session.add(ClipAccess(customer_id=user, clip_id=clip))
    await tap(sessions, settings, keys, 301, f"spin:{ticket}")
    async with sessions() as session:
        assert (await session.get(Customer, user)).views == 1
        assert await session.scalar(select(func.count()).select_from(RandomSpin)) == 0


async def test_technical_retention_keeps_spin_and_access_without_blocking_cleanup(app):
    from gramly_partners.maintenance import cleanup_tick
    sessions, settings, keys, user, clip, _ = await setup(app)
    ticket = await confirm(sessions, settings, keys)
    await tap(sessions, settings, keys, 301, f"spin:{ticket}")
    async with sessions() as session, session.begin():
        spin = await session.get(RandomSpin, ticket)
        spin.stage = "done"
        dice = await session.get(Outbox, spin.dice_outbox_id)
        dice.status, dice.sent_at = "sent", utcnow()-timedelta(days=40)
    assert await cleanup_tick(sessions, "outbox") == 1
    async with sessions() as session:
        spin = await session.get(RandomSpin, ticket)
        assert spin.stage == "done" and spin.dice_outbox_id is None
        assert await session.get(ClipAccess, (user, clip))
