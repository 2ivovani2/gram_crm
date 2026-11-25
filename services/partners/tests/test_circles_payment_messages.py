import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
from test_circles import tap
from test_circles_stars import Telegram, setup_stars

from gramly_partners import circles_bot, circles_payments, worker
from gramly_partners.circles_gateways import METHODS
from gramly_partners.circles_models import Customer, Order
from gramly_partners.circles_ui import EMOJI, invoice_message
from gramly_partners.models import Outbox, utcnow
from gramly_partners.payments import enqueue
from gramly_partners.telegram import TelegramError, plain_payload

pytestmark = pytest.mark.asyncio


async def test_verified_invoice_messages_and_distinct_icons():
    icons = [EMOJI[role][0] for role in ["purchases", METHODS["stripe"][1], METHODS["cashcrypto"][1]]]
    assert len(set(icons)) == 3
    message = invoice_message("order", "https://example.test/pay", "К оплате: <b>50 RUB</b>.")
    assert "<b>Счёт</b>" in message["text"] and "Gramly" not in message["text"]
    fallback = plain_payload(message)
    assert "tg-emoji" not in fallback["text"] and "💵" in fallback["text"]


@pytest.mark.parametrize("delete_rejected", [False, True])
async def test_only_success_removes_all_invoice_links_before_receipt(app, monkeypatch, delete_rejected):
    sessions, settings, keys, _, _, pack = await setup_stars(app)
    await tap(sessions, settings, keys, 301, f"buy:{pack}:{circles_bot.pack_attempt(35, stars=True)}")
    assert await circles_payments.stars_invoice_step(sessions, settings, Telegram(), keys)
    async with sessions() as session, session.begin():
        order = await session.scalar(select(Order))
        user = await session.get(Customer, order.customer_id)
        # Reopening an existing invoice produces another link, tracked independently.
        enqueue(session, keys, None, 301, "sendMessage", {"chat_id": 301,
            **invoice_message(order.id, order.invoice_url, "К оплате: <b>35 Stars</b>.")})
        await session.execute(update(Outbox).where(Outbox.method != "sendMessage").values(status="cancelled"))
        await session.execute(update(Outbox).where(Outbox.method == "sendMessage").values(status="cancelled"))
        # Leave only the two financial messages, not unrelated menu screens.
        for row in await session.scalars(select(Outbox)):
            if "_circles_invoice" in json.loads(keys.decrypt(row.payload_ciphertext)):
                row.status = "pending"
    clock = utcnow() + timedelta(minutes=1)
    monkeypatch.setattr(worker, "utcnow", lambda: clock)
    calls = []

    async def call(token, method, payload):
        assert not any(key.startswith("_circles_") for key in payload)
        calls.append((method, payload))
        if method == "deleteMessage" and delete_rejected:
            raise TelegramError("telegram_rejected")
        return {"message_id": 100 + len(calls)}

    telegram = SimpleNamespace(call=call)

    async def drain():
        nonlocal clock
        for _ in range(30):
            clock += timedelta(seconds=2)
            async with sessions() as session, session.begin():
                await session.execute(update(Outbox).where(Outbox.status == "pending").values(due_at=clock))
            item = await worker.claim(sessions, Outbox, 90, lane="reply")
            if item is None:
                break
            await worker.process_outbox(sessions, settings, telegram, keys, *item)
        else:
            pytest.fail("outbox did not drain")

    await drain()
    assert [m for m, _ in calls] == ["sendMessage", "sendMessage"]
    async with sessions() as session, session.begin():
        order = await session.scalar(select(Order))
        assert order.invoice_message_ids == [101, 102]
        assert order.status == "pending"
        user = await session.get(Customer, order.customer_id)
        await circles_payments.fulfill(session, keys, user, order, utcnow(), "verified-charge", settings=settings)
    await drain()
    deletion_positions = [i for i, (method, _) in enumerate(calls) if method == "deleteMessage"]
    receipt_positions = [i for i, (method, payload) in enumerate(calls)
                         if method == "sendMessage" and "Оплата подтверждена" in payload["text"]]
    assert len(deletion_positions) == 2 and len(receipt_positions) == 1
    assert max(deletion_positions) < receipt_positions[0]
    assert {calls[i][1]["message_id"] for i in deletion_positions} == {101, 102}
    async with sessions() as session:
        assert await session.scalar(select(Customer.views)) == 10
        assert (await session.scalar(select(Order))).invoice_message_ids is None


async def test_payment_racing_invoice_send_still_cleans_link_before_receipt(app, monkeypatch):
    sessions, settings, keys, _, _, pack = await setup_stars(app)
    await tap(sessions, settings, keys, 301, f"buy:{pack}:{circles_bot.pack_attempt(35, stars=True)}")
    assert await circles_payments.stars_invoice_step(sessions, settings, Telegram(), keys)
    async with sessions() as session, session.begin():
        for row in await session.scalars(select(Outbox)):
            if "_circles_invoice" not in json.loads(keys.decrypt(row.payload_ciphertext)):
                row.status = "cancelled"
    calls = []
    clock = utcnow() + timedelta(minutes=1)
    monkeypatch.setattr(worker, "utcnow", lambda: clock)

    async def call(token, method, payload):
        calls.append((method, payload))
        if len(calls) == 1:
            async with sessions() as session, session.begin():
                order = await session.scalar(select(Order).with_for_update())
                user = await session.get(Customer, order.customer_id)
                await circles_payments.fulfill(session, keys, user, order, utcnow(), "charge", settings=settings)
        return {"message_id": 777}

    for _ in range(12):
        clock += timedelta(seconds=2)
        async with sessions() as session, session.begin():
            await session.execute(update(Outbox).where(Outbox.status == "pending").values(due_at=clock))
        if item := await worker.claim(sessions, Outbox, 90, lane="reply"):
            await worker.process_outbox(sessions, settings, SimpleNamespace(call=call), keys, *item)
    assert [method for method, _ in calls] == ["sendMessage", "deleteMessage", "sendMessage"]
    assert calls[1][1]["message_id"] == 777
    assert "Оплата подтверждена" in calls[2][1]["text"]
