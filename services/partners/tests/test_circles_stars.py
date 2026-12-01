import asyncio
import json
from urllib.parse import urlsplit

import pytest
from sqlalchemy import func, select
from test_circles import catalog, context, tap

from gramly_partners import circles_bot, circles_payments, worker
from gramly_partners.circles_models import Author, AuthorAccess, Clip, ClipAccess, Customer, Order, Pack
from gramly_partners.models import InboxEvent, Outbox, utcnow
from gramly_partners.payment_models import PaymentReceipt

pytestmark = pytest.mark.asyncio


async def setup_stars(app):
    sessions, settings, keys = context(app)
    settings.circles_direct_sales = settings.circles_direct_checkout_enabled = True
    settings.circles_stars_checkout_enabled = settings.telegram_test_environment = True
    clip_id, author_id, pack_id, _ = await catalog(sessions)
    async with sessions() as session, session.begin():
        author = await session.get(Author, author_id)
        author.resale_allowed, author.telegram_username, author.stars_price = True, "test_creator", 50
        (await session.get(Clip, clip_id)).stars_price = 20
        (await session.get(Pack, pack_id)).stars_price = 35
    return sessions, settings, keys, clip_id, author_id, pack_id


class Telegram:
    payload: dict

    async def call(self, _, method, payload):
        assert method == "createInvoiceLink"
        assert payload["currency"] == "XTR" and payload["provider_token"] == ""
        self.payload = payload
        return "https://t.me/$test-stars"


@pytest.mark.parametrize("kind, amount", [("views", 35), ("clip", 20), ("author", 50)])
async def test_stars_settle_each_purchase_once(app, kind, amount):
    sessions, settings, keys, clip, author, pack = await setup_stars(app)
    buyer = 301
    if kind == "views":
        callback = f"buy:{pack}:{circles_bot.pack_attempt(amount, stars=True)}"
        other = f"buy:{pack}:{circles_bot.pack_attempt(amount, stars=True)}"
    else:
        target = clip if kind == "clip" else author
        async with sessions() as session:
            quote = await circles_bot.sale_offer(session, kind, target, stars=True)
        other = callback = f"pay:{kind}:{target}:{circles_bot.offer_revision(*quote, stars=True)}"
    await asyncio.gather(tap(sessions, settings, keys, buyer, callback),
                         tap(sessions, settings, keys, buyer, other))
    telegram = Telegram()
    assert await circles_payments.stars_invoice_step(sessions, settings, telegram, keys)
    assert not await circles_payments.stars_invoice_step(sessions, settings, telegram, keys)
    assert telegram.payload["prices"][0]["amount"] == amount
    payload = telegram.payload["payload"]

    async def handle(update, sequence, realm="test"):
        async with sessions() as session, session.begin():
            event = InboxEvent(source_key=f"payment:stars:{realm}:owner",
                update_id=sequence, actor_telegram_id=buyer, payload_ciphertext=keys.encrypt(json.dumps(update)),
                status="processing", lease_token="test-lease")
            session.add(event)
            await session.flush()
            identifier = event.id
        await worker.process_inbox(sessions, settings, telegram, keys, identifier, "test-lease")

    def checkout(query_id, *, actor=buyer, total=amount):
        return {"pre_checkout_query": {"id": query_id, "invoice_payload": payload, "from": {"id": actor},
                                      "total_amount": total, "currency": "XTR"}}

    def payment(charge, *, total=amount, event="successful_payment"):
        return {"message": {"from": {"id": buyer}, "date": int(utcnow().timestamp()),
                           event: {"invoice_payload": payload, "currency": "XTR",
                                   "total_amount": total, "telegram_payment_charge_id": charge}}}

    await handle(checkout("wrong-buyer", actor=302), 1)
    await handle(checkout("wrong-total", total=amount + 1), 2)
    await handle(checkout("wrong-realm"), 3, "live")
    settings.circles_stars_offers_enabled = False
    await handle(checkout("approved"), 4)
    await handle(checkout("second"), 5)
    settings.circles_stars_checkout_enabled = False
    await handle(payment("test-charge"), 6)
    await asyncio.gather(handle(payment("test-charge"), 7), handle(payment("new-charge"), 8))

    async with sessions() as session:
        orders = list(await session.scalars(select(Order)))
        settled = [row for row in orders if row.status == "paid"]
        assert len(settled) == 1
        order = settled[0]
        assert all(row.cancelled_at and row.status == "cancelled" and not row.provider_invoice_id
                   for row in orders if row.id != order.id)
        assert (order.provider, order.stars_amount, order.price_cents, order.status) == ("telegram_stars", amount, None, "paid")
        assert order.checkout_query_id == "approved"
        assert order.last_error_code == "stars_payment_needs_review"
        rows = list(await session.scalars(select(Outbox).order_by(Outbox.id)))
        answers = [json.loads(keys.decrypt(row.payload_ciphertext)) for row in rows if row.method == "answerPreCheckoutQuery"]
        assert [answer["ok"] for answer in answers] == [False, False, False, True, False]
        texts = [json.loads(keys.decrypt(row.payload_ciphertext))["text"] for row in rows if row.method == "sendMessage"]
        assert sum("Оплата подтверждена" in text for text in texts) == 1
        assert (await session.scalar(select(Customer.views))) == (10 if kind == "views" else 0)
        if kind != "views":
            assert "@test_creator" in next(text for text in texts if "Оплата подтверждена" in text)
        assert (await session.scalar(select(func.count()).select_from(ClipAccess))) == (kind != "views")
        assert (await session.scalar(select(func.count()).select_from(AuthorAccess))) == (kind == "author")
        receipts = list(await session.scalars(select(PaymentReceipt.status).order_by(PaymentReceipt.id)))
        assert receipts == ["applied", "review"]

    await handle(payment("test-charge", event="refunded_payment"), 9)
    async with sessions() as session:
        assert await session.scalar(select(Order.status).where(Order.id == order.id)) == "refunded"
        assert await session.scalar(select(Order.last_error_code).where(Order.id == order.id)) == "refund_access_review"


async def test_stars_reject_old_quote_and_support_opens_telegram_draft(app):
    sessions, settings, keys, _, _, pack = await setup_stars(app)
    buyer = 301
    await tap(sessions, settings, keys, buyer, f"buy:{pack}:{circles_bot.pack_attempt(751)}")
    await tap(sessions, settings, keys, buyer, f"buy:{pack}:{circles_bot.pack_attempt(36, stars=True)}")
    await tap(sessions, settings, keys, buyer, "support:views:10")
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
        rows = await session.scalars(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id))
        messages = [json.loads(keys.decrypt(row.payload_ciphertext)) for row in rows]
    assert "Цена изменилась" in messages[0]["text"]
    assert "Цена изменилась" in messages[1]["text"]
    buttons = [button for row in messages[2]["reply_markup"]["inline_keyboard"] for button in row]
    url = urlsplit(next(button["url"] for button in buttons if "url" in button))
    assert (url.scheme, url.netloc, url.path) == ("https", "t.me", "/test_support")
    assert not url.query


async def test_stars_enabling_preserves_crypto_and_reopen_after_catalog_price_change(app):
    sessions, settings, keys, _, _, pack = await setup_stars(app)
    buyer = 301
    settings.circles_stars_checkout_enabled = False
    await tap(sessions, settings, keys, buyer, f"buy:{pack}:{circles_bot.pack_attempt(750)}")
    settings.circles_stars_checkout_enabled = True
    class Crypto:
        async def create_invoice(self, amount, payload, label, ttl):
            return {"invoice_id": 811, "payload": payload, "currency_type": "fiat", "fiat": "USD",
                    "amount": amount, "status": "active", "bot_invoice_url": "https://t.me/$crypto-fixture"}
    assert await circles_payments.step(sessions, settings, Crypto(), keys)
    async with sessions() as session, session.begin():
        order = await session.scalar(select(Order))
        assert order.status == "pending" and order.price_cents == 750 and order.provider == "crypto_pay"
        order.status = "expired"  # A separate, provider-confirmed expiry permits the next purchase.

    await tap(sessions, settings, keys, buyer, f"buy:{pack}:{circles_bot.pack_attempt(35, stars=True)}")
    telegram = Telegram()
    assert await circles_payments.stars_invoice_step(sessions, settings, telegram, keys)
    async with sessions() as session, session.begin():
        (await session.get(Pack, pack)).stars_price = 40
    async with sessions() as session, session.begin():
        query = {"id": "stale", "invoice_payload": telegram.payload["payload"], "from": {"id": buyer},
                 "currency": "XTR", "total_amount": 35}
        await circles_payments.process_stars_update(session, settings, keys, {"pre_checkout_query": query},
                                                   bot_id=None, ingress_is_test=True)
    await tap(sessions, settings, keys, buyer, f"buy:{pack}:{circles_bot.pack_attempt(40, stars=True)}")
    async with sessions() as session:
        rows = list((await session.execute(select(Order.stars_amount, Order.status)
                                          .where(Order.provider == "telegram_stars")
                                          .order_by(Order.created_at))).all())
        answer = await session.scalar(select(Outbox).where(Outbox.method == "answerPreCheckoutQuery"))
        assert rows == [(35, "cancelled"), (40, "queued")]
        assert json.loads(keys.decrypt(answer.payload_ciphertext))["ok"] is False


@pytest.mark.parametrize("stars", [True, False])
async def test_views_shop_names_payment_methods_and_keeps_sbp_without_stars_price(app, stars):
    from datetime import timedelta
    sessions, settings, keys, _, _, pack_id = await setup_stars(app)
    settings.gateways_enabled = True
    settings.gateway_methods = ["sbp"]
    settings.gateway_bigpay_api_key = "sk_test_fake"
    settings.gateway_rotation_epoch = utcnow() - timedelta(hours=8)
    settings.circles_stars_checkout_enabled = stars
    async with sessions() as session, session.begin():
        (await session.get(Pack, pack_id)).rub_price_cents = 19900
        session.add(Pack(kind="views", units=25, price_cents=1500, published=True))
    await tap(sessions, settings, keys, 301, "shop:views:0")
    async with sessions() as session:
        row = await session.scalar(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id.desc()).limit(1))
        message = json.loads(keys.decrypt(row.payload_ciphertext))
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
    buttons = [button for row in message["reply_markup"]["inline_keyboard"] for button in row]
    assert any(button["text"] == "Crypto Pay" for button in buttons)
    assert any(button["text"] == "СБП · ₽" for button in buttons)
    assert any(button["text"] == "Telegram Stars" for button in buttons) is stars
    assert not any("circles:buy:" in button.get("callback_data", "") for button in buttons)
    await tap(sessions, settings, keys, 301, f"method:views:{'stars' if stars else 'crypto'}:0")
    async with sessions() as session:
        row = await session.scalar(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id.desc()).limit(1))
        message = json.loads(keys.decrypt(row.payload_ciphertext))
    buttons = [button for row in message["reply_markup"]["inline_keyboard"] for button in row]
    payment = next(button for button in buttons if "callback_data" in button and "circles:buy:" in button["callback_data"])
    assert ("35 Stars" if stars else "7.50 USD") in payment["text"]
    assert not any("url" in button for button in buttons)
    if stars:
        assert not any("25 просмотров" in button["text"] for button in buttons)
        assert sum("circles:buy:" in button.get("callback_data", "") for button in buttons) == 1
    await tap(sessions, settings, keys, 301, "method:views:sbp:0")
    async with sessions() as session:
        row = await session.scalar(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id.desc()).limit(1))
        message = json.loads(keys.decrypt(row.payload_ciphertext))
    buttons = [button for row in message["reply_markup"]["inline_keyboard"] for button in row]
    support = next(button for button in buttons if "10 просмотров" in button["text"])
    assert "199.00 ₽" in support["text"]
    assert all(button.get("icon_custom_emoji_id") for button in buttons)
    assert "circles:cash:" in support["callback_data"]
    assert not any("url" in button for button in buttons)
    assert not any("25 просмотров" in button["text"] for button in buttons)
    assert not any("None" in button["text"] for button in buttons)


async def test_author_offer_and_purchased_bundle_hide_clip_names_and_counts(app):
    sessions, settings, keys, clip, author, _ = await setup_stars(app)
    async with sessions() as session, session.begin():
        (await session.get(Clip, clip)).title = "Hidden internal clip name"
        (await session.get(Author, author)).price_cents = 700
    for action in (f"author:{author}", f"offer:author:{author}", f"offer:clip:{clip}"):
        await tap(sessions, settings, keys, 301, action)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        amount, purchase = await circles_bot.sale_offer(session, "author", author, stars=True)
        order = Order(customer_id=user.id, kind="author", target_id=author, purchase=purchase,
                      units=1, provider="telegram_stars", is_test=True, stars_amount=amount,
                      status="paid", expires_at=utcnow())
        session.add(order)
        session.add(ClipAccess(customer_id=user.id, clip_id=clip))
        await session.flush()
        order_id = order.id
    await tap(sessions, settings, keys, 301, f"bought:{order_id}")
    await tap(sessions, settings, keys, 301, "history:0")
    async with sessions() as session:
        rows = await session.scalars(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id))
        messages = [json.loads(keys.decrypt(row.payload_ciphertext)) for row in rows]
        assert (await session.get(Order, order_id)).purchase["clips"][0]["title"] == "Hidden internal clip name"
        assert await session.scalar(select(Customer.views)) == 0
    assert len(messages) == 5
    for message in messages:
        assert "Hidden internal clip name" not in json.dumps(message, ensure_ascii=False)
        assert "кружков:" not in message["text"].lower()
        assert "кружков у автора" not in message["text"].lower()
    offer_buttons = [button for row in messages[1]["reply_markup"]["inline_keyboard"] for button in row]
    assert any("Telegram Stars" in button["text"] for button in offer_buttons)
    assert any("Crypto Pay" in button["text"] for button in offer_buttons)
    assert not any("СБП" in button["text"] for button in offer_buttons)
    assert "Открыть кружок 1" in json.dumps(messages[3], ensure_ascii=False)
