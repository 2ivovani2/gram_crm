"""A new chat must never change business identity or reuse an old Telegram message."""
import json

import httpx
import pytest
from sqlalchemy import func, select
from test_circles import catalog, context, tap
from test_circles_stars import Telegram as InvoiceTelegram
from test_circles_stars import setup_stars

from gramly_partners import circles_bot, circles_notices, circles_payments, circles_random, webhooks, worker
from gramly_partners.circles_models import ClipAccess, Customer, CustomerBotState, Order, RandomSpin
from gramly_partners.interface_transport import payment_notice
from gramly_partners.models import InboxEvent, Outbox, utcnow

pytestmark = pytest.mark.asyncio


def move(sessions, settings):
    settings.retired_interface_bot_id = settings.interface_bot_id
    settings.retired_interface_bot_token = settings.interface_bot_token
    settings.retired_interface_webhook_secret = "old-test-webhook-secret-000000000000"
    settings.interface_bot_token = "654321:new-test-only"
    settings.interface_bot_username = "new_test_bot"
    settings.interface_webhook_secret = "new-test-webhook-secret-000000000000"
    sessions.configure(info={"transport_settings": settings})


class NoSend:
    async def call(self, *args, **kwargs):
        raise AssertionError("Old chats must stay silent")


async def dispatch(sessions, settings, keys, row_id, telegram=None):
    async with sessions() as session, session.begin():
        row = await session.get(Outbox, row_id)
        row.status, row.lease_token = "processing", "test-lease"
    await worker.process_outbox(sessions, settings, telegram or NoSend(), keys, row_id, "test-lease")


async def test_start_preserves_entitlements_and_archives_only_chat_state(app):
    sessions, settings, keys = context(app)
    settings.circles_direct_sales = True
    clip, _, _, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user.views, user.reveals, user.trial_remaining, user.opted_in = 19, 2, 1, False
        user.screen = {"message_id": 999, "version": "old", "random_confirm": "old-ticket"}
        user.delivery_blocked = True
        session.add(ClipAccess(customer_id=user.id, clip_id=clip, reaction=1))
        old_id = user.id
    move(sessions, settings)
    await tap(sessions, settings, keys, 301)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session:
        user = await session.scalar(select(Customer))
        assert (user.id, user.views, user.reveals, user.trial_remaining, user.opted_in) == (old_id, 19, 2, 1, False)
        assert user.interface_bot_id == 654321 and not user.delivery_blocked
        assert "message_id" not in user.screen and not user.screen.get("random_confirm")
        old = await session.get(CustomerBotState, (old_id, 123456))
        assert old.snapshot["screen"]["message_id"] == 999 and old.snapshot["delivery_blocked"]
        assert (await session.get(ClipAccess, (old_id, clip))).reaction == 1
        rows = list(await session.scalars(select(Outbox).where(Outbox.interface_bot_id == 654321)))
        assert rows and all(json.loads(keys.decrypt(row.payload_ciphertext)).get("message_id") != 999 for row in rows)


async def test_retired_webhook_is_silent_but_payment_dedup_is_per_bot(app):
    sessions, settings, keys = context(app)
    settings.interface_webhook_secret = "old-test-webhook-secret-000000000000"
    app.include_router(webhooks.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test.invalid") as client:
        update = {"update_id": 33, "message": {"from": {"id": 301}, "successful_payment": {"invoice_payload": "unmatched"}}}
        old = {"X-Telegram-Bot-Api-Secret-Token": settings.interface_webhook_secret}
        assert (await client.post("/webhooks/owner", headers=old, json=update)).status_code == 200
        move(sessions, settings)
        new = {"X-Telegram-Bot-Api-Secret-Token": settings.interface_webhook_secret}
        assert (await client.post("/webhooks/interfaces/654321", headers=new, json=update)).status_code == 200
        assert (await client.post("/webhooks/interfaces/654321", headers=new, json=update)).status_code == 200
        assert (await client.post("/webhooks/interfaces/654321", headers=old, json=update)).status_code == 403
        assert (await client.post("/webhooks/owner", headers=old, json={"update_id": 34, "message": {"text": "/start"}})).status_code == 200
    async with sessions() as session:
        rows = list(await session.scalars(select(InboxEvent).order_by(InboxEvent.id)))
        assert len(rows) == 2
        assert [r.interface_bot_id for r in rows] == [123456, 654321]
        assert rows[0].source_key != rows[1].source_key


async def test_old_outbox_cancelled_and_new_receipt_waits_for_start(app):
    sessions, settings, keys = context(app)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session:
        old_ids = list(await session.scalars(select(Outbox.id)))
    move(sessions, settings)
    for identifier in old_ids:
        await dispatch(sessions, settings, keys, identifier)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        receipt = payment_notice(session, settings, keys, user, {"chat_id": 301, "text": "Paid"})
        await session.flush()
        receipt_id = receipt.id
        assert receipt.status == "waiting_start"
    await tap(sessions, settings, keys, 301)
    async with sessions() as session:
        assert all(r == "cancelled" for r in await session.scalars(select(Outbox.status).where(Outbox.id.in_(old_ids))))
        assert (await session.get(Outbox, receipt_id)).status == "pending"


async def test_old_stars_receipts_require_original_bot_and_grant_only_once(app):
    sessions, settings, keys, _, _, pack = await setup_stars(app)
    await tap(sessions, settings, keys, 301, f"buy:{pack}:{circles_bot.pack_attempt(35, stars=True)}")
    telegram = InvoiceTelegram()
    await circles_payments.stars_invoice_step(sessions, settings, telegram, keys)
    payload = telegram.payload["payload"]
    query = {"pre_checkout_query": {"id": "old-approved", "invoice_payload": payload,
        "from": {"id": 301}, "total_amount": 35, "currency": "XTR"}}
    async with sessions() as session, session.begin():
        await circles_payments.process_stars_update(session, settings, keys, query, bot_id=None, ingress_is_test=True)
    move(sessions, settings)
    async with sessions() as session:
        order_id = await session.scalar(select(Order.id))
    paid = {"message": {"from": {"id": 301}, "date": int(utcnow().timestamp()), "successful_payment": {
        "invoice_payload": payload, "currency": "XTR", "total_amount": 35, "telegram_payment_charge_id": "old-charge"}}}
    async with sessions() as session, session.begin():
        session.info["interface_origin"] = 654321
        await circles_payments.process_stars_update(session, settings, keys, paid, bot_id=None, ingress_is_test=True)
    async with sessions() as session:
        assert await session.scalar(select(Customer.views)) == 0
    for _ in range(2):
        async with sessions() as session, session.begin():
            session.info["interface_origin"] = 123456
            await circles_payments.process_stars_update(session, settings, keys, paid, bot_id=None, ingress_is_test=True)
    async with sessions() as session:
        assert await session.scalar(select(Customer.views)) == 10
        assert (await session.get(Order, order_id)).status == "paid"
        waiting = list(await session.scalars(select(Outbox).where(Outbox.status == "waiting_start")))
        assert len(waiting) == 1 and waiting[0].interface_bot_id == 654321
    paid["message"]["refunded_payment"] = paid["message"].pop("successful_payment")
    async with sessions() as session, session.begin():
        session.info["interface_origin"] = 123456
        await circles_payments.process_stars_update(session, settings, keys, paid, bot_id=None, ingress_is_test=True)
    async with sessions() as session:
        assert (await session.get(Order, order_id)).status == "refunded"
        assert await session.scalar(select(Customer.views)) == 10


@pytest.mark.parametrize("unknown", [False, True])
async def test_paid_random_result_keeps_same_clip_without_another_charge(app, unknown):
    sessions, settings, keys = context(app)
    settings.circles_direct_sales = settings.circles_random_enabled = True
    clip, _, _, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user.views = 4
        session.add(ClipAccess(customer_id=user.id, clip_id=clip))
        dice = Outbox(chat_id=301, method="sendDice", status="unknown" if unknown else "cancelled",
                      interface_bot_id=123456, payload_ciphertext=keys.encrypt("{}"))
        session.add(dice)
        await session.flush()
        session.add(RandomSpin(id="a" * 32, customer_id=user.id, clip_id=clip,
                               dice_outbox_id=dice.id, interface_bot_id=123456))
    move(sessions, settings)
    assert not await circles_random.tick(sessions, settings, keys)
    await tap(sessions, settings, keys, 301)
    assert await circles_random.tick(sessions, settings, keys)
    async with sessions() as session:
        spin = await session.get(RandomSpin, "a" * 32)
        assert spin.stage == ("unknown" if unknown else "text")
        assert spin.clip_id == clip and await session.scalar(select(Customer.views)) == 4
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 1
        assert await session.scalar(select(func.count()).select_from(Outbox).where(Outbox.method == "sendDice")) == 1


async def test_old_notices_do_not_contact_audience_before_new_start(app):
    sessions, settings, keys = context(app)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user.opted_in, user.idle_due = True, utcnow()
    move(sessions, settings)
    assert not await circles_notices.tick(sessions, settings, keys)
    async with sessions() as session:
        assert await session.scalar(select(Customer.interface_bot_id)) == 123456


async def test_pending_old_paid_receipt_is_rebuilt_once_without_invoice_cleanup(app):
    sessions, settings, keys, _, _, pack = await setup_stars(app)
    await tap(sessions, settings, keys, 301, f"buy:{pack}:{circles_bot.pack_attempt(35, stars=True)}")
    async with sessions() as session, session.begin():
        order = await session.scalar(select(Order))
        user = await session.get(Customer, order.customer_id)
        order.invoice_message_ids = [999]
        await circles_payments.fulfill(session, keys, user, order, utcnow(), "paid-before-move", settings=settings)
        await session.flush()
        order_id = order.id
    async with sessions() as session:
        receipts = list(await session.scalars(select(Outbox)))
        old_id = next(r.id for r in receipts if json.loads(keys.decrypt(r.payload_ciphertext)).get("_circles_paid"))
    move(sessions, settings)
    await dispatch(sessions, settings, keys, old_id)
    await worker.process_outbox(sessions, settings, NoSend(), keys, old_id, "test-lease")
    async with sessions() as session:
        rows = list(await session.scalars(select(Outbox).where(Outbox.status == "waiting_start")))
        assert len(rows) == 1 and rows[0].interface_bot_id == 654321
        assert (await session.get(Order, order_id)).invoice_message_ids == [999]
        assert await session.scalar(select(Customer.views)) == 10


async def test_retired_checkout_batches_never_reach_provider_creation(app, monkeypatch):
    from datetime import timedelta
    from unittest.mock import AsyncMock

    from gramly_partners import circles_gateways
    from gramly_partners.gateway_models import GatewayCheckout

    sessions, settings, keys = context(app)
    _, _, pack, _ = await catalog(sessions)
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        for index in range(21):
            order = Order(customer_id=user.id, pack_id=pack, kind="views", units=10,
                provider="hosted", gateway_amount=1000, gateway_currency="RUB", gateway_method="sbp",
                is_test=True, expires_at=utcnow() + timedelta(hours=1))
            session.add(order)
            await session.flush()
            session.add(GatewayCheckout(idempotency_key=f"retired-{index}", target_kind="circles", target_id=order.id,
                payer_id=user.id, method="sbp", amount=1000, currency="RUB", is_test=True, snapshot={},
                expires_at=order.expires_at))
    move(sessions, settings)
    provider = AsyncMock(return_value=False)
    monkeypatch.setattr(circles_gateways, "step", provider)
    assert await circles_gateways.tick(sessions, settings, keys, None)
    assert await circles_gateways.tick(sessions, settings, keys, None)
    provider.assert_not_awaited()
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Order).where(Order.status == "cancelled")) == 21
        assert await session.scalar(select(func.count()).select_from(GatewayCheckout).where(GatewayCheckout.status == "failed")) == 21
    assert not await circles_gateways.tick(sessions, settings, keys, None)
    provider.assert_awaited_once()
