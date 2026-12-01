import asyncio
import json
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select, update
from test_circles import tap
from test_circles_stars import Telegram, setup_stars

from gramly_partners import circles_bot, circles_payments, payments
from gramly_partners.circles_models import Author, Clip, Customer, Order, Pack
from gramly_partners.circles_screen import prepare_screen, version_markup
from gramly_partners.models import Outbox, utcnow

pytestmark = pytest.mark.asyncio


async def setup(app):
    sessions, settings, keys, clip, author, pack = await setup_stars(app)
    settings.gateways_enabled = True
    settings.gateway_methods = ["sbp"]
    settings.gateway_bigpay_api_key = "sk_test_fake"
    settings.gateway_rotation_epoch = utcnow() - timedelta(hours=8)
    async with sessions() as session, session.begin():
        (await session.get(Author, author)).price_cents = 700
        (await session.get(Author, author)).rub_price_cents = 10000
        (await session.get(Clip, clip)).price_cents = 250
        (await session.get(Clip, clip)).rub_price_cents = 3000
        (await session.get(Pack, pack)).rub_price_cents = 19900
    return sessions, settings, keys, {"clip":clip, "author":author, "views":pack}


async def screen(sessions, keys):
    async with sessions() as session:
        row = await session.scalar(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id.desc()).limit(1))
        return json.loads(keys.decrypt(row.payload_ciphertext))


def buttons(message):
    return [button for row in message["reply_markup"]["inline_keyboard"] for button in row]


class Crypto:
    async def create_invoice(self, amount, payload, label, ttl):
        return {"invoice_id":811, "payload":payload, "amount":amount, "fiat":"USD", "currency_type":"fiat",
                "status":"active", "bot_invoice_url":"https://t.me/$crypto-fixture"}


@pytest.mark.parametrize("kind", ["views", "clip", "author"])
@pytest.mark.parametrize("method", ["stars", "crypto"])
async def test_method_first_then_one_currency_and_idempotent_invoice(app, kind, method):
    sessions, settings, keys, targets = await setup(app)
    target = targets[kind]
    route = "shop:views:0" if kind == "views" else f"offer:{kind}:{target}"
    await tap(sessions, settings, keys, 301, route)
    first = await screen(sessions, keys)
    options = [button for button in buttons(first) if "circles:method:" in button.get("callback_data", "")]
    assert [button["text"] for button in options] == ["Telegram Stars", "Crypto Pay", "СБП · ₽"]
    assert not any("circles:buy:" in button.get("callback_data", "") or "circles:pay:" in button.get("callback_data", "") for button in buttons(first))
    await tap(sessions, settings, keys, 301, f"method:{kind}:{method}:{0 if kind == 'views' else target}")
    quote = await screen(sessions, keys)
    payment = next(button for button in buttons(quote) if any(prefix in button.get("callback_data", "") for prefix in ("circles:buy:","circles:pay:")))
    assert ("Stars" if method == "stars" else "USD") in payment["text"]
    assert ("USD" if method == "stars" else "Stars") not in payment["text"]
    assert not any("url" in button for button in buttons(quote))
    callback = payment["callback_data"].partition("~")[0].removeprefix("circles:")
    await asyncio.gather(*(tap(sessions, settings, keys, 301, callback) for _ in range(2)))
    async with sessions() as session:
        order = (await session.scalars(select(Order))).one()
        assert order.provider == ("telegram_stars" if method == "stars" else "crypto_pay")
        assert (order.price_cents is None) == (method == "stars")
        assert (order.stars_amount is None) == (method == "crypto")
    if method == "stars":
        settings.circles_stars_offers_enabled = False
        assert await circles_payments.stars_invoice_step(sessions, settings, Telegram(), keys)
    else:
        assert settings.circles_stars_checkout_enabled
        assert await circles_payments.step(sessions, settings, Crypto(), keys)
        raw = {"invoice_id":811, "payload":circles_payments.PREFIX+order.id, "currency_type":"fiat", "fiat":"USD",
               "amount":str(Decimal(order.price_cents)/100), "status":"paid", "paid_at":utcnow().isoformat(),
               "paid_asset":"USDT", "paid_amount":"1"}
        for _ in range(2):
            async with sessions() as session, session.begin():
                await payments.verify_crypto(session, keys, raw, is_test=True, settings=settings)
        async with sessions() as session:
            assert (await session.get(Order,order.id)).status == "paid"
            if kind == "views":
                assert await session.scalar(select(Customer.views)) == 10


@pytest.mark.parametrize("kind", ["views", "clip", "author"])
async def test_sbp_has_only_ruble_quotes_and_creates_order_after_selection(app, kind):
    sessions, settings, keys, targets = await setup(app)
    target = 0 if kind == "views" else targets[kind]
    await tap(sessions, settings, keys, 301, f"method:{kind}:sbp:{target}")
    message = await screen(sessions,keys)
    assert "Stars" not in message["text"] and "USD" not in message["text"]
    payment = next(button for button in buttons(message) if "circles:cash:" in button.get("callback_data", ""))
    assert not any("url" in button for button in buttons(message))
    assert any(token in payment["text"] + message["text"] for token in ("RUB", "₽"))
    assert "комисси" in message["text"]
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
    async with sessions() as session, session.begin():
        from gramly_partners.circles_screen import finish_screen
        user = await session.scalar(select(Customer))
        await finish_screen(session, keys, user, user.screen["pending"]["id"], message["_circles_screen"], 17, "text", False)
    await tap(sessions, settings, keys, 301, payment["callback_data"].removeprefix("circles:"))
    async with sessions() as session:
        order = await session.scalar(select(Order))
        assert order.provider == "hosted" and order.gateway_currency == "RUB"


@pytest.mark.parametrize("action,source_message,force", [("notice:random",222,True), ("random",222,True),
                                                        ("notice:profile",222,True), ("random~current",111,False)])
async def test_transactional_notification_opens_confirmation_below_receipt(app, action, source_message, force):
    sessions, settings, keys, _ = await setup(app)
    settings.circles_random_enabled = True
    await tap(sessions, settings, keys, 301)
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer))
        user.views = 20
        user.screen = {**user.screen,"message_id":111,"kind":"text","version":"current","pending":{}}
        await session.execute(update(Outbox).values(status="cancelled"))
    await tap(sessions, settings, keys, 301, action, message_id=source_message)
    message = await screen(sessions,keys)
    metadata = message["_circles_screen"]
    assert metadata["force_send"] is force
    assert prepare_screen({"message_id":111,"kind":"text"}, dict(message), metadata)[0] == ("sendMessage" if force else "editMessageText")
    if "random" in action:
        assert "Открыть случайный кружок за 1 просмотр?" == message["text"]
    async with sessions() as session:
        assert await session.scalar(select(Customer.views)) == 20


async def test_currency_switch_keeps_an_existing_invoice_and_frozen_price(app):
    sessions, settings, keys, targets = await setup(app)
    target = targets["author"]
    await tap(sessions,settings,keys,301,f"method:author:crypto:{target}")
    quote = await screen(sessions,keys)
    callback = next(button["callback_data"] for button in buttons(quote) if "circles:pay:" in button.get("callback_data", ""))
    await tap(sessions,settings,keys,301,callback.partition("~")[0].removeprefix("circles:"))
    assert await circles_payments.step(sessions,settings,Crypto(),keys)
    async with sessions() as session, session.begin():
        (await session.get(Author,target)).price_cents = 999
    await tap(sessions,settings,keys,301,f"method:author:stars:{target}")
    async with sessions() as session:
        order = (await session.scalars(select(Order))).one()
        assert order.price_cents == 700 and order.provider == "crypto_pay" and order.status == "pending"
        invoices = [json.loads(keys.decrypt(row.payload_ciphertext)) for row in await session.scalars(select(Outbox))]
        assert any(message.get("_circles_invoice") == order.id and
                   any("url" in button for button in buttons(message)) for message in invoices)
    version_markup({"inline_keyboard":[[{"text":"Pay","callback_data":"circles:pay:author:2147483647:s"+"f"*20}]]}, "12345678")


async def test_provider_flags_are_independent_and_cannot_be_bypassed(app):
    sessions, settings, keys, targets = await setup(app)
    settings.crypto_pay_enabled = False
    await tap(sessions,settings,keys,301,"shop:views:0")
    labels = [button["text"] for button in buttons(await screen(sessions,keys))]
    assert "Telegram Stars" in labels and "Crypto Pay" not in labels
    await tap(sessions,settings,keys,301,f"buy:{targets['views']}:{circles_bot.pack_attempt(750)}")
    settings.crypto_pay_enabled = True
    settings.circles_stars_checkout_enabled = False
    await tap(sessions,settings,keys,301,f"buy:{targets['views']}:{circles_bot.pack_attempt(35,stars=True)}")
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0


@pytest.mark.parametrize("kind", ["views", "clip", "author"])
async def test_hidden_stars_preserves_other_methods_and_rejects_old_quotes(app, kind):
    sessions, settings, keys, targets = await setup(app)
    target = 0 if kind == "views" else targets[kind]
    route = "shop:views:0" if kind == "views" else f"offer:{kind}:{target}"
    await tap(sessions, settings, keys, 301, route)
    before = [b["text"] for b in buttons(await screen(sessions, keys))
              if "circles:method:" in b.get("callback_data", "")]
    assert "Telegram Stars" in before
    await tap(sessions, settings, keys, 301, f"method:{kind}:stars:{target}")
    quote = await screen(sessions, keys)
    old_buy = next(b["callback_data"] for b in buttons(quote)
                   if any(prefix in b.get("callback_data", "") for prefix in ("circles:buy:", "circles:pay:")))
    settings.circles_stars_offers_enabled = False
    await tap(sessions, settings, keys, 301, route)
    after = [b["text"] for b in buttons(await screen(sessions, keys))
             if "circles:method:" in b.get("callback_data", "")]
    assert after == [label for label in before if label != "Telegram Stars"]
    await tap(sessions, settings, keys, 301, f"method:{kind}:stars:{target}")
    assert not any("circles:buy:" in b.get("callback_data", "") or "circles:pay:" in b.get("callback_data", "")
                   for b in buttons(await screen(sessions, keys)))
    await tap(sessions, settings, keys, 301, old_buy.partition("~")[0].removeprefix("circles:"))
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
    assert circles_payments.stars_enabled(settings)
