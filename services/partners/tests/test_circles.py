import asyncio
import json
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select, update

from gramly_partners import circles_bot, circles_notices, circles_payments, media, payments, worker
from gramly_partners.circles_admin import router
from gramly_partners.circles_models import (
    Author,
    AuthorAccess,
    Clip,
    ClipAccess,
    Customer,
    NoticeConfig,
    Order,
    Pack,
    Task,
    TaskClaim,
)
from gramly_partners.circles_ui import EMOJI
from gramly_partners.crypto import TokenKeyring
from gramly_partners.models import Media, Outbox, utcnow
from gramly_partners.telegram import TelegramError

pytestmark = pytest.mark.asyncio


def context(app):
    settings = app.state.settings
    settings.circles_enabled = True
    settings.circles_checkout_enabled = True
    settings.crypto_pay_enabled = True
    settings.crypto_pay_api_token = "fake-token"
    settings.payment_terms_url = "https://example.test/terms"
    settings.payment_support_username = "test_support"
    return app.state.sessions, settings, TokenKeyring.parse(settings.token_encryption_keys)


async def tap(sessions, settings, keyring, actor, action=None, *, text="/start", message_id=17, at=None):
    user = {"id": actor, "username": f"reader{actor}", "first_name": "Reader"}
    message = {"chat": {"type": "private", "id": actor}, "from": user, "text": text, "message_id": message_id}
    payload = {"message": message} if action is None else {
        "callback_query": {"from": user, "message": message, "id": "callback", "data": f"circles:{action}"},
    }
    async with sessions() as session, session.begin():
        await circles_bot.handle(session, settings, keyring, SimpleNamespace(created_at=at or utcnow()), payload)


async def catalog(sessions):
    async with sessions() as session, session.begin():
        item = Media(id="circles-test", storage_key="test", size_bytes=12, content_type="video/mp4", uploaded_by="test")
        author = Author(name="Author", gender="female", teaser="Teaser", profile="Full profile", published=True)
        session.add_all([item, author])
        await session.flush()
        clip = Clip(author_id=author.id, media_id=item.id, title="Clip", published_at=utcnow())
        pack = Pack(kind="views", units=10, price_cents=750, published=True)
        task = Task(title="First view", kind="clips", target=1, reward_kind="reveals", reward=1, published=True)
        session.add_all([clip, pack, task])
        await session.flush()
        return clip.id, author.id, pack.id, task.id


async def test_native_menu_and_storefront_screens(app):
    sessions, settings, keyring = context(app)
    _, author, _, _ = await catalog(sessions)
    await tap(sessions, settings, keyring, 601)
    for label in ("Смотреть анкеты", "Профиль", "Лента", "Задания", "Магазин"):
        await tap(sessions, settings, keyring, 601, text=label)
    await tap(sessions, settings, keyring, 601, "filter:female")
    await tap(sessions, settings, keyring, 601, "close")
    async with sessions() as session:
        rows = list(await session.scalars(select(Outbox).order_by(Outbox.id)))
        messages = [json.loads(keyring.decrypt(row.payload_ciphertext)) for row in rows if row.method == "sendMessage"]
        welcome, authors, profile, feed, tasks, shop, filtered, home = messages
        keyboard = welcome["reply_markup"]["inline_keyboard"]
        assert [len(row) for row in keyboard] == [1, 2, 2, 1]
        assert keyboard[0][0]["style"] == "success"
        assert len({button["icon_custom_emoji_id"] for row in keyboard for button in row}) == 6
        assert all("~" in button["callback_data"] for row in keyboard for button in row)
        assert "Reader" in welcome["text"]
        assert welcome["text"].count("<tg-emoji ") == 5
        assert "Teaser" in authors["text"] and "Full profile" not in authors["text"]
        assert authors["reply_markup"]["inline_keyboard"][0][0]["callback_data"].partition("~")[0] == f"circles:reveal:{author}"
        assert "Баланс" in profile["text"] and "Настройка ленты" in feed["text"]
        assert "выполнено 0/1" in tasks["text"] and "Оплата через Crypto Pay" in shop["text"]
        for message in (authors, profile, feed, tasks, shop, filtered):
            menu = message["reply_markup"]["inline_keyboard"][-1][0]
            assert menu["callback_data"].partition("~")[0] == "circles:menu"
        assert shop["reply_markup"]["inline_keyboard"][-2][0]["style"] == "primary"
        assert "Женская" in filtered["text"] and "Я — бот «Кружочки»" in home["text"]
        cleanup = [json.loads(keyring.decrypt(row.payload_ciphertext))["message_id"]
                   for row in rows if row.method == "deleteMessage"]
        assert cleanup == [17] * 6


async def test_legal_documents_are_accessible_in_storefront(app):
    sessions, settings, keyring = context(app)
    for action, message in [
        (None, "/start"), ("rules", ""), (None, "Магазин"), (None, "/help"),
        (None, "/privacy@CirclesBot"), (None, "/terms"),
    ]:
        await tap(sessions, settings, keyring, 601, action, text=message)
    async with sessions() as session:
        rows = await session.scalars(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id))
        messages = [json.loads(keyring.decrypt(row.payload_ciphertext)) for row in rows]
    privacy = "https://partners.gramly.tech/partners/circles/privacy.html"
    terms = "https://partners.gramly.tech/partners/circles/terms.html"
    for message in messages[:4]:
        assert privacy in message["text"] and terms in message["text"]
        assert message["link_preview_options"]["is_disabled"]
    assert privacy in messages[4]["text"] and terms not in messages[4]["text"]
    assert terms in messages[5]["text"] and settings.payment_terms_url not in messages[5]["text"]


async def test_replayed_checkout_and_verified_payment_credit_only_once(app):
    sessions, settings, keyring = context(app)
    clip, author, pack, task = await catalog(sessions)
    # Repeated tabs and taps use one open invoice. An old button cannot create another after settlement.
    attempts = [f"buy:{pack}:{'a' * 32}", f"buy:{pack}:{'b' * 32}"]
    await asyncio.gather(*(tap(sessions, settings, keyring, 301, attempt) for attempt in attempts))

    class Crypto:
        created = 0
        raw: dict

        async def create_invoice(self, amount, payload, title, ttl):
            self.created += 1
            assert amount == "7.50" and title == "Пополнение баланса Gramly" and ttl > 0
            self.raw = {"invoice_id": 70 + self.created, "payload": payload, "currency_type": "fiat", "fiat": "USD", "amount": amount,
                        "status": "active", "bot_invoice_url": "https://t.me/CryptoBot?start=mock"}
            return self.raw

    gateway = Crypto()
    assert await circles_payments.step(sessions, settings, gateway, keyring)
    assert gateway.created == 1
    paid = {**gateway.raw, "status": "paid", "paid_amount": "7.50", "paid_asset": "USDT",
            "paid_at": utcnow().isoformat()}

    async def receipt(is_test=True, raw=paid):
        async with sessions() as session, session.begin():
            await payments.verify_crypto(session, keyring, raw, is_test=is_test)

    await receipt(False)
    async with sessions() as session:
        assert await session.scalar(select(Customer.views)) == 0
    await asyncio.gather(receipt(), receipt())
    await tap(sessions, settings, keyring, 301, attempts[1])
    await asyncio.gather(*(tap(sessions, settings, keyring, 301, f"clip:{clip}") for _ in range(2)))
    await asyncio.gather(*(tap(sessions, settings, keyring, 301, f"claim:{task}") for _ in range(2)))
    await asyncio.gather(*(tap(sessions, settings, keyring, 301, f"reveal:{author}") for _ in range(2)))
    await tap(sessions, settings, keyring, 301, f"like:{clip}")
    await tap(sessions, settings, keyring, 301, f"dislike:{clip}")
    await tap(sessions, settings, keyring, 301, "reveals:0")
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Order).where(Order.cancelled_at.is_(None))) == 1
        assert await session.scalar(select(Order.price_cents)) == 750
        assert await session.scalar(select(Customer.views)) == 9
        assert await session.scalar(select(Customer.reveals)) == 0
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 1
        assert await session.scalar(select(ClipAccess.reaction)) == -1
        assert await session.scalar(select(func.count()).select_from(TaskClaim)) == 1
        assert await session.scalar(select(func.count()).select_from(AuthorAccess)) == 1
        row = await session.scalar(select(Outbox).where(Outbox.method == "sendVideoNote").limit(1))
        payload = json.loads(keyring.decrypt(row.payload_ciphertext))
        buttons = payload["reply_markup"]["inline_keyboard"]
        assert buttons[0][0]["icon_custom_emoji_id"] != buttons[0][1]["icon_custom_emoji_id"]
        assert buttons[-2][0]["style"] == "success"
        assert buttons[-1][0]["callback_data"].startswith("circles:menu~")
        message_edit = await session.scalar(select(Outbox).where(Outbox.method == "editMessageReplyMarkup")
                                            .order_by(Outbox.id.desc()).limit(1))
        edited = json.loads(keyring.decrypt(message_edit.payload_ciphertext))
        assert edited["message_id"] == 17
        assert edited["reply_markup"]["inline_keyboard"][0][1]["text"] == "Не нравится 1"
        assert await circles_bot.delivery_media(session, settings, 301, payload)
        assert await circles_bot.delivery_media(session, settings, 302, payload) is None

    await tap(sessions, settings, keyring, 301, f"buy:{pack}:{'c' * 32}")
    assert await circles_payments.step(sessions, settings, gateway, keyring)
    next_receipt = {**paid, **gateway.raw, "status": "paid"}
    await receipt(raw={**next_receipt, "amount": "8.00"})
    await receipt(raw=next_receipt)
    async with sessions() as session:
        assert await session.scalar(select(Customer.views)) == 9
        assert await session.scalar(select(Order.last_error_code).where(Order.status == "review")) == "invoice_mismatch"


async def test_reminders_and_first_view_attribution(app):
    sessions, settings, keyring = context(app)
    clip, _, _, _ = await catalog(sessions)
    await tap(sessions, settings, keyring, 301)
    async with sessions() as session:
        inviter = await session.scalar(select(Customer).where(Customer.telegram_id == 301))
        assert not inviter.opted_in and inviter.idle_due is None
    await tap(sessions, settings, keyring, 302, text=f"/start ref_{inviter.id}")
    await tap(sessions, settings, keyring, 302, f"clip:{clip}")
    await tap(sessions, settings, keyring, 302, "notices:on")
    async with sessions() as session, session.begin():
        user = await session.scalar(select(Customer).where(Customer.telegram_id == 302))
        assert user.inviter_id == inviter.id and not user.qualified_at
        assert not await session.scalar(select(ClipAccess.clip_id))
        user.views = 1
        user.idle_due = utcnow() - timedelta(minutes=1)
        user.daily_due = utcnow() - timedelta(minutes=1)
        clip_item = await session.get(Clip, clip)
        clip_item.published_at = utcnow() - timedelta(hours=1)
    assert await circles_notices.tick(sessions, settings, keyring)
    assert await circles_notices.tick(sessions, settings, keyring)
    assert not await circles_notices.tick(sessions, settings, keyring)
    await tap(sessions, settings, keyring, 302, text="/stop")
    await tap(sessions, settings, keyring, 302, "off")  # Legacy reminder button.
    async with sessions() as session:
        assert await session.scalar(select(Customer.opted_in).where(Customer.telegram_id == 302))
    await tap(sessions, settings, keyring, 302, "notices")
    await tap(sessions, settings, keyring, 302, "notices:off")
    await tap(sessions, settings, keyring, 302, f"clip:{clip}")
    await tap(sessions, settings, keyring, 302)
    async with sessions() as session:
        user = await session.scalar(select(Customer).where(Customer.telegram_id == 302))
        assert user.qualified_at and user.inviter_id == inviter.id
        assert not user.opted_in and user.idle_due is None and user.daily_due is None
        notices = list(await session.scalars(select(Outbox).where(Outbox.circles_notice)))
        assert [notice.status for notice in notices] == ["cancelled", "cancelled"]


async def test_direct_store_idle_reminder_is_default_and_respects_opt_out(app, monkeypatch):
    sessions, settings, keyring = context(app)
    settings.circles_direct_sales = True
    started = utcnow()
    clock = started + timedelta(seconds=1)
    monkeypatch.setattr(worker, "utcnow", lambda: clock)
    monkeypatch.setattr(circles_notices, "utcnow", lambda: clock)
    notices = []

    async def telegram_call(_token, method, payload):
        if method == "sendMessage" and "Продолжим просмотр?" in payload["text"]:
            notices.append(payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        return {"message_id": 1}

    telegram = SimpleNamespace(call=telegram_call)

    async def dispatch_replies():
        while item := await worker.claim(sessions, Outbox, 90, lane="reply"):
            await worker.process_outbox(sessions, settings, telegram, keyring, *item)

    await tap(sessions, settings, keyring, 301, at=started)
    await dispatch_replies()
    async with sessions() as session:
        customer = await session.scalar(select(Customer))
        assert customer.opted_in
        assert customer.idle_due == started + timedelta(minutes=2)
    last_activity = started + timedelta(minutes=1)
    clock = last_activity
    await tap(sessions, settings, keyring, 301, text="Профиль", at=last_activity)
    await dispatch_replies()
    due = last_activity + timedelta(minutes=2)
    async with sessions() as session:
        assert await session.scalar(select(Customer.idle_due)) == due
    clock = due - timedelta(seconds=1)
    assert not await circles_notices.tick(sessions, settings, keyring)
    clock = due
    assert await circles_notices.tick(sessions, settings, keyring)
    assert not await circles_notices.tick(sessions, settings, keyring)
    await dispatch_replies()
    assert notices == ["circles:notice:reminder"]

    async with sessions() as session:
        screen = await session.scalar(select(Customer.screen))
    await tap(sessions, settings, keyring, 301, f"notices:off~{screen['version']}",
              message_id=screen["message_id"], at=due + timedelta(seconds=1))
    await tap(sessions, settings, keyring, 301, at=due + timedelta(seconds=2))
    async with sessions() as session:
        customer = await session.scalar(select(Customer))
        assert not customer.opted_in and customer.idle_due is None
        assert await session.scalar(select(Outbox.status).where(Outbox.circles_notice)) == "sent"


async def test_scheduled_reminders_follow_moscow_slots(app, monkeypatch):
    sessions, settings, keyring = context(app)
    day = datetime(2026, 11, 16, 10, tzinfo=circles_bot.MOSCOW)
    settings.circles_direct_sales = settings.circles_reactivation_enabled = True
    async with sessions() as session, session.begin():
        session.add(NoticeConfig(id=1, enabled=True, interval_hours=4, message="Загляни в кружочки"))
        user = await circles_bot.customer(session, {"id": 301}, settings.payment_environment == "test",
                                          day - timedelta(hours=5), "", keyring=keyring, direct=True)
        assert user.opted_in and user.idle_due == user.last_activity_at + timedelta(minutes=2)
        user.idle_due = None
        assert user.daily_due == day
    for next_hour in (14, 18, 22, 10):
        monkeypatch.setattr(circles_notices, "utcnow", lambda day=day: day)
        assert await circles_notices.tick(sessions, settings, keyring)
        assert not await circles_notices.tick(sessions, settings, keyring)
        expected = day.replace(hour=next_hour) if next_hour != 10 else day.replace(hour=10) + timedelta(days=1)
        async with sessions() as session:
            assert await session.scalar(select(Customer.daily_due)) == expected
        day = expected
    async with sessions() as session:
        rows = list(await session.scalars(select(Outbox).where(Outbox.circles_notice)))
        assert len(rows) == 4
        for row in rows:
            payload = json.loads(keyring.decrypt(row.payload_ciphertext))
            assert "Загляни" in payload["text"]
            assert len(payload["reply_markup"]["inline_keyboard"]) == 1


async def test_admin_author_upload_publication_and_search(app, monkeypatch):
    sessions, settings, keyring = context(app)
    app.include_router(router)
    await tap(sessions, settings, keyring, 381)
    root = "/api/admin/v1/partners"
    headers = {"X-Gramly-Partners-Admin-Secret": settings.admin_proxy_secret, "X-Authentik-Username": "operator",
               "X-Authentik-Groups": "gramly-owners", "X-Gramly-Admin-Request": "1", "Origin": settings.admin_origin}

    async def validated(path):
        assert open(path, "rb").read() == b"test-video"

    async def validated_photo(path):
        assert open(path, "rb").read() == b"test-photo"
        return "jpg", "image/jpeg"

    class Storage:
        def upload_fileobj(self, stream, *args, **kwargs):
            assert stream.read() in {b"test-video", b"test-photo"}

        def close(self):
            pass

    monkeypatch.setattr(media, "validate_video", validated)
    monkeypatch.setattr(media, "validate_photo", validated_photo)
    monkeypatch.setattr(media, "storage", lambda _settings: Storage())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 8090)),
                                base_url=settings.admin_origin) as client:
        assert (await client.get(f"{root}/circles/customers")).status_code == 403
        assert (await client.get(f"{root}/circles/emoji")).status_code == 403
        catalog = await client.get(f"{root}/circles/emoji", headers=headers)
        assert catalog.status_code == 200
        assert {"role": "shop", "id": EMOJI["shop"][0], "fallback": EMOJI["shop"][1]} in catalog.json()
        found = await client.get(f"{root}/circles/customers", headers=headers,
                                 params={"q": "@reader381", "is_test": True})
        assert found.json()["items"][0]["telegram_id"] == 381
        author = await client.post(f"{root}/circles/authors", headers={**headers, "Idempotency-Key": "author-0001"},
            json={"name": "Author", "gender": "female", "teaser": "Short", "profile": "Full", "published": True})
        assert author.status_code == 200, author.text
        upload = await client.post(f"{root}/media", headers={**headers, "Idempotency-Key": "upload-0001"},
                                   files={"file": ("circle.mp4", b"test-video", "video/mp4")})
        assert upload.status_code == 200, upload.text
        clip = await client.post(f"{root}/circles/clips", headers={**headers, "Idempotency-Key": "circle-0001"},
            json={"title": "New clip", "author_id": author.json()["id"], "media_id": upload.json()["id"],
                  "sort_order": 42, "status": "published"})
        assert clip.status_code == 200, clip.text
        image = await client.post(f"{root}/media?kind=photo", headers={**headers, "Idempotency-Key": "upload-photo-1"},
                                  files={"file": ("author.jpg", b"test-photo", "image/jpeg")})
        assert image.status_code == 200, image.text
        author_url = f"{root}/circles/authors/{author.json()['id']}"
        fields = {"name": "Author", "gender": "female", "teaser": "Short", "profile": "Full", "published": True,
                  "photo_id": image.json()["id"], "telegram_username": "AuthorName", "price_cents": 500}
        rejected = await client.put(author_url, headers={**headers, "Idempotency-Key": "author-photo-1"}, json=fields)
        assert rejected.status_code == 422
        emoji_id, fallback = EMOJI["shop"]
        teaser = f"Short\n{fallback}"
        spans = {"teaser": [
            {"type": "bold", "offset": 0, "length": 5},
            {"type": "custom_emoji", "offset": 6, "length": len(fallback.encode("utf-16-le")) // 2,
             "custom_emoji_id": emoji_id},
        ]}
        saved = await client.put(author_url, headers={**headers, "Idempotency-Key": "author-photo-2"},
                                 json={**fields, "resale_allowed": True, "teaser": teaser, "rich_text": spans,
                                       "stars_price": 39, "rub_price_cents": 10900})
        assert saved.status_code == 200 and saved.json()["photo_url"], saved.text
        assert saved.json()["rich_text"] == spans and saved.json()["stars_price"] == 39
        assert saved.json()["rub_price_cents"] == 10900
        settings.circles_direct_sales = True
        await tap(sessions, settings, keyring, 382, f"author:{author.json()['id']}")
        async with sessions() as session:
            payload = await session.scalar(select(Outbox.payload_ciphertext).where(Outbox.method == "sendPhoto"))
            caption = json.loads(keyring.decrypt(payload))["caption"]
        assert f'<b>Short</b>\n<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>' in caption
        assert "Full" not in caption and "AuthorName" not in caption
        listing = await client.get(f"{root}/circles/clips", headers=headers,
                                   params={"status": "published", "processing": "legacy", "q": "Author"})
        assert listing.status_code == 200, listing.text
        items = listing.json()["items"]
        assert [(row["id"], row["media_id"]) for row in items] == [(clip.json()["id"], upload.json()["id"])]
        removed = await client.put(author_url, headers={**headers, "Idempotency-Key": "author-photo-3"},
                                   json={**fields, "resale_allowed": True, "photo_id": None})
        assert removed.status_code == 200 and removed.json()["photo_url"] is None
        policy = await client.put(f"{root}/circles/notifications", headers={**headers, "Idempotency-Key": "notice-0001"},
                                  json={"enabled": True, "interval_hours": 3, "message": "Вернись"})
        assert policy.status_code == 200 and policy.json()["interval_hours"] == 3
        ledger = await client.get(f"{root}/circles/purchases?is_test=true", headers=headers)
        assert ledger.json()["paid"] is None and ledger.json()["summary_state"] == "unknown"
    async with sessions() as session:
        row = await session.get(Clip, clip.json()["id"])
        assert row.published_at and row.sort_order == 42
        assert ledger.json()["revenue_usd"] is None


@pytest.mark.parametrize("existing", [None, 0, 1, 3])
async def test_direct_trial_allowance_is_once_and_preserves_existing_balances(app, existing):
    sessions, settings, keyring = context(app)
    settings.circles_direct_sales = True
    if existing is not None:
        await tap(sessions, settings, keyring, 301)
        async with sessions() as session, session.begin():
            user = await session.scalar(select(Customer))
            user.trial_remaining, user.views = existing, 17
    await asyncio.gather(*(tap(sessions, settings, keyring, 301) for _ in range(2)))
    async with sessions() as session:
        users = list(await session.scalars(select(Customer)))
        assert len(users) == 1
        assert users[0].trial_remaining == (2 if existing is None else existing)
        assert users[0].views == (0 if existing is None else 17)


async def test_direct_store_trials_and_immutable_purchases(app):
    sessions, settings, keyring = context(app)
    settings.circles_direct_sales = settings.circles_direct_checkout_enabled = True
    first, author_id, pack_id, task = await catalog(sessions)

    async def add_clip(session, name):
        file = Media(id=name, storage_key=name, size_bytes=1, content_type="video/mp4", uploaded_by="test")
        session.add(file)
        await session.flush()
        clip = Clip(title=name, author_id=author_id, media_id=name, price_cents=250, published_at=utcnow())
        session.add(clip)
        await session.flush()
        return clip.id

    async with sessions() as session, session.begin():
        author = await session.get(Author, author_id)
        author.telegram_username, author.resale_allowed, author.price_cents = "PrivateContact", True, 900
        (await session.get(Clip, first)).price_cents = 250
        other = [await add_clip(session, f"Clip {n}") for n in range(2, 6)]
    await tap(sessions, settings, keyring, 301)
    await asyncio.gather(*(tap(sessions, settings, keyring, 301, f"clip:{first}") for _ in range(2)))
    await tap(sessions, settings, keyring, 301, "next")
    await tap(sessions, settings, keyring, 301, "next")
    await tap(sessions, settings, keyring, 301)
    await tap(sessions, settings, keyring, 301, "next")
    await tap(sessions, settings, keyring, 301, f"author:{author_id}")
    await tap(sessions, settings, keyring, 301, f"claim:{task}")
    async with sessions() as session:
        assert await session.scalar(select(Customer.trial_remaining)) == 0
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 2
        assert await session.scalar(select(func.count()).select_from(TaskClaim)) == 0
        messages = [json.loads(keyring.decrypt(row.payload_ciphertext)) for row in
                    await session.scalars(select(Outbox).where(Outbox.method == "sendMessage"))]
        assert any("Пробных кружков осталось: 2" in msg["text"] for msg in messages)
        assert any("У вас закончились просмотры" in msg["text"] for msg in messages)
        assert all("PrivateContact" not in msg["text"] for msg in messages)

    await tap(sessions, settings, keyring, 301, f"buy:{pack_id}:{circles_bot.pack_attempt(500)}")
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Order)) == 0
    await asyncio.gather(*(tap(sessions, settings, keyring, 301, f"buy:{pack_id}:{circles_bot.pack_attempt(750)}")
                           for _ in range(2)))
    async with sessions() as session:
        order = (await session.scalars(select(Order).where(Order.kind == "views", Order.cancelled_at.is_(None)))).one()
        assert (order.pack_id, order.units) == (pack_id, 10)
    raw = {"invoice_id": 811, "payload": circles_payments.PREFIX + order.id, "currency_type": "fiat",
           "fiat": "USD", "amount": str(Decimal(order.price_cents) / 100), "status": "paid",
           "paid_asset": "USDT", "paid_amount": "1", "paid_at": utcnow().isoformat()}
    for _ in range(2):
        async with sessions() as session, session.begin():
            await payments.verify_crypto(session, keyring, raw, is_test=True)
    async with sessions() as session:
        assert await session.scalar(select(Customer.views)) == 10

    async def checkout(kind, target):
        async with sessions() as session:
            quote = await circles_bot.sale_offer(session, kind, target)
        ticket = circles_bot.offer_revision(*quote)
        action = f"pay:{kind}:{target}:{ticket}"
        await asyncio.gather(*(tap(sessions, settings, keyring, 301, action) for _ in range(2)))
        async with sessions() as session:
            return (await session.scalars(select(Order).where(Order.kind == kind))).one()

    async def settle(order, invoice):
        raw = {"invoice_id": invoice, "payload": circles_payments.PREFIX + order.id, "currency_type": "fiat",
               "fiat": "USD", "amount": str(Decimal(order.price_cents) / 100), "status": "paid",
               "paid_asset": "USDT", "paid_amount": "1", "paid_at": utcnow().isoformat()}

        async def confirm():
            async with sessions() as session, session.begin():
                await payments.verify_crypto(session, keyring, raw, is_test=True)

        await asyncio.gather(confirm(), confirm())
        async with sessions() as session:
            receipts = [json.loads(keyring.decrypt(row.payload_ciphertext)) for row in
                        await session.scalars(select(Outbox).where(Outbox.method == "sendMessage"))]
            matching = [receipt for receipt in receipts if "Оплата подтверждена" in receipt.get("text", "")
                        and f"circles:bought:{order.id}" in json.dumps(receipt.get("reply_markup"))]
            assert len(matching) == 1
            assert "@PrivateContact" in matching[0]["text"]
            assert matching[0]["protect_content"] is True

    fourth, fifth = other[2], other[3]
    single = await checkout("clip", fourth)
    await settle(single, 812)
    await tap(sessions, settings, keyring, 301, f"offer:clip:{fourth}")
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 3
        assert not await session.scalar(select(ClipAccess).where(ClipAccess.clip_id == fifth))
        row = await session.scalar(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id.desc()).limit(1))
        assert "@PrivateContact" in json.loads(keyring.decrypt(row.payload_ciphertext))["text"]

    bundle = await checkout("author", author_id)
    assert [item["id"] for item in bundle.purchase["clips"]] == [first, *other]
    async with sessions() as session, session.begin():
        late = await add_clip(session, "Published after checkout")
    await settle(bundle, 813)
    await tap(sessions, settings, keyring, 301, f"bought:{bundle.id}")
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Order).where(Order.status == "paid")) == 3
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 5
        assert not await session.scalar(select(ClipAccess).where(ClipAccess.clip_id == late))
        assert await session.scalar(select(AuthorAccess.author_id)) == author_id


async def test_author_pages_advance_and_end_without_wrapping(app):
    sessions, settings, keyring = context(app)
    settings.circles_direct_sales = True
    _, first, _, _ = await catalog(sessions)
    async with sessions() as session, session.begin():
        author = Author(name="Second", gender="female", teaser="Second preview", profile="Full", published=True)
        session.add(author)
        await session.flush()
        second = author.id
    await tap(sessions, settings, keyring, 301, text="Смотреть анкеты")
    await tap(sessions, settings, keyring, 301, f"authors:{second}")
    await tap(sessions, settings, keyring, 301, f"authors:{first}")
    async with sessions() as session:
        screens = [json.loads(keyring.decrypt(row.payload_ciphertext)) for row in
                   await session.scalars(select(Outbox).where(Outbox.method == "sendMessage").order_by(Outbox.id))]
        assert len(screens) == 3
        assert "Second preview" in screens[0]["text"] and "Teaser" in screens[1]["text"]
        assert "Анкеты закончились" in screens[2]["text"]


async def test_reactivation_skips_recent_activity_blocked_chats_and_duplicates(app, monkeypatch):
    sessions, settings, keyring = context(app)
    settings.circles_direct_sales = settings.circles_reactivation_enabled = True
    slot = datetime(2026, 11, 16, 13, tzinfo=circles_bot.MOSCOW)
    monkeypatch.setattr(circles_notices, "utcnow", lambda: slot)
    async with sessions() as session, session.begin():
        session.add(NoticeConfig(id=1, enabled=True, interval_hours=3, message="Вернись"))
        for ident, hours, blocked in ((301, 4, False), (302, 2, False), (303, 4, True)):
            user = await circles_bot.customer(session, {"id": ident}, True, slot - timedelta(hours=hours), "", keyring=keyring, direct=True)
            user.delivery_blocked, user.idle_due = blocked, None
            user.daily_due = slot.replace(hour=14)
    assert await circles_notices.tick(sessions, settings, keyring)
    assert await circles_notices.tick(sessions, settings, keyring)
    assert not await circles_notices.tick(sessions, settings, keyring)
    async with sessions() as session:
        rows = list(await session.scalars(select(Outbox).where(Outbox.circles_notice)))
        assert [row.chat_id for row in rows] == [301]
        assert json.loads(keyring.decrypt(rows[0].payload_ciphertext))["text"] == "Вернись"


async def test_active_screen_removes_replaced_messages_and_preserves_access(app, monkeypatch):
    sessions, settings, keyring = context(app)
    settings.circles_direct_sales = True
    _, author_id, _, _ = await catalog(sessions)
    async with sessions() as session, session.begin():
        session.add_all([
            Media(id="second-video", storage_key="second", content_type="video/mp4", size_bytes=1, uploaded_by="test"),
            Media(id="screen-photo", storage_key="photo", content_type="image/jpeg", size_bytes=1, uploaded_by="test"),
        ])
        await session.flush()
        session.add(Clip(author_id=author_id, media_id="second-video", title="Second", published_at=utcnow()))
        author = await session.get(Author, author_id)
        author.resale_allowed, author.photo_id = True, "screen-photo"

    async def test_media(settings, media_record, file):
        file.write(b"fixture")
        file.seek(0)

    monkeypatch.setattr(media, "download_video", test_media)
    current_id = 100
    calls = []
    errors = {}

    async def telegram_call(token, method, payload, **kwargs):
        nonlocal current_id
        calls.append((method, payload))
        if payload.get("reply_markup", {}).get("remove_keyboard") and errors.pop("remove_keyboard", False):
            raise TelegramError("telegram_transport", ambiguous=True)
        error = errors.pop((method, payload.get("message_id")), None) or errors.pop(method, None)
        if error:
            raise TelegramError(error)
        if method in {"sendMessage", "sendPhoto", "sendVideoNote"}:
            current_id += 1
            return {"message_id": current_id}
        return True

    telegram = SimpleNamespace(call=telegram_call)

    async def drain():
        while item := await worker.claim(sessions, Outbox, 90):
            try:
                await worker.process_outbox(sessions, settings, telegram, keyring, *item)
            except TelegramError as error:
                await worker.retry(sessions, Outbox, *item, error, settings, keyring)
            async with sessions() as session, session.begin():
                await session.execute(update(Outbox).where(Outbox.sent_at.is_not(None))
                                      .values(sent_at=utcnow() - timedelta(seconds=2)))

    async def screen(actor=601):
        async with sessions() as session:
            return await session.scalar(select(Customer.screen).where(Customer.telegram_id == actor))

    async def legacy_screen(actor, state):
        async with sessions() as session, session.begin():
            user = await circles_bot.customer(session, {"id": actor}, True, utcnow(), "", keyring=keyring, direct=True)
            user.screen = {key: value for key, value in state.items() if key != "reply_keyboard_removed"}
            user.screen = {**user.screen, "kind": "welcome"}

    def keyboard_removals():
        return [(method, payload) for method, payload in calls if payload.get("reply_markup", {}).get("remove_keyboard")]

    def deletions():
        return [payload["message_id"] for method, payload in calls if method == "deleteMessage"]

    await tap(sessions, settings, keyring, 601, text="Обычное сообщение", message_id=8)
    await drain()
    assert [method for method, _ in calls] == ["deleteMessage"]
    assert (await screen()).get("message_id") is None

    await tap(sessions, settings, keyring, 601, message_id=9)
    await drain()
    welcome = await screen()
    welcome_payload = next(payload for method, payload in calls if method == "sendMessage")
    assert welcome_payload["reply_markup"]["inline_keyboard"] and deletions() == [8, 9]
    assert welcome["kind"] == "text" and welcome["reply_keyboard_removed"] and not keyboard_removals()
    shortcut = welcome_payload["reply_markup"]["inline_keyboard"][-1][0]
    assert shortcut["callback_data"] == f"circles:purchases:0~{welcome['version']}"
    await legacy_screen(601, welcome)

    await tap(sessions, settings, keyring, 601, text="Лента", message_id=10)
    await drain()
    feed = await screen()
    assert feed["reply_keyboard_removed"] and len(keyboard_removals()) == 1
    assert deletions() == [8, 9, 10, welcome["message_id"], feed["message_id"] + 1]
    await tap(sessions, settings, keyring, 601, f"filter:female~{feed['version']}", message_id=feed["message_id"])
    await drain()
    filtered = await screen()
    assert filtered["message_id"] == feed["message_id"]
    assert any(method == "editMessageText" and "Женская" in p["text"] for method, p in calls)
    await tap(sessions, settings, keyring, 601, f"close~{filtered['version']}", message_id=feed["message_id"])
    await drain()
    assert (await screen())["kind"] == "text" and (await screen())["message_id"] == feed["message_id"]

    await tap(sessions, settings, keyring, 601, text="Смотреть кружки", message_id=11)
    await drain()
    first = await screen()
    assert first["kind"] == "video"
    assert any(method == "sendVideoNote" and payload["reply_markup"]["inline_keyboard"] for method, payload in calls)
    action = f"next~{first['version']}"
    await asyncio.gather(*(tap(sessions, settings, keyring, 601, action, message_id=first["message_id"]) for _ in range(2)))
    await drain()
    second = await screen()
    assert second["kind"] == "video" and first["message_id"] != second["message_id"]
    assert [method for method, _ in calls].count("sendVideoNote") == 2
    assert first["message_id"] in deletions()
    assert max(i for i, (method, _) in enumerate(calls) if method == "sendVideoNote") < next(
        i for i, (method, payload) in enumerate(calls)
        if method == "deleteMessage" and payload["message_id"] == first["message_id"]
    )
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 2

    errors["sendPhoto"] = "telegram_forbidden"
    author_action = f"author:{author_id}~{second['version']}"
    await tap(sessions, settings, keyring, 601, author_action, message_id=second["message_id"])
    await drain()
    assert (await screen())["message_id"] == second["message_id"]
    assert second["message_id"] not in deletions()
    assert not any(method == "editMessageReplyMarkup" and p["message_id"] == second["message_id"] for method, p in calls)
    await tap(sessions, settings, keyring, 601, author_action, message_id=second["message_id"])
    await drain()
    photo = await screen()
    assert photo["kind"] == "photo" and second["message_id"] in deletions()
    await tap(sessions, settings, keyring, 601, f"author:{author_id}~{photo['version']}", message_id=photo["message_id"])
    await drain()
    assert (await screen())["message_id"] == photo["message_id"]
    assert any(method == "editMessageMedia" and p["message_id"] == photo["message_id"] for method, p in calls)
    await tap(sessions, settings, keyring, 601, text="Профиль", message_id=12)
    await drain()
    profile = await screen()
    assert photo["message_id"] in deletions() and 12 in deletions()

    errors["editMessageText"] = "edit_target_missing"
    errors["deleteMessage", profile["message_id"]] = "telegram_rejected"
    await tap(sessions, settings, keyring, 601, text="/catalog", message_id=13)
    await drain()
    assert (await screen())["message_id"] != profile["message_id"]
    assert any(method == "editMessageReplyMarkup" and p["message_id"] == profile["message_id"] for method, p in calls)
    async with sessions() as session, session.begin():
        payments.enqueue(session, keyring, None, 601, "sendMessage", {"chat_id": 601, "text": "Оплата получена"})
    await drain()
    receipt_id = current_id
    await tap(sessions, settings, keyring, 601, "notice:reminder", message_id=91)
    await drain()
    assert any("Продолжим просмотр?" in p.get("text", "") for _, p in calls)
    active = await screen()
    await tap(sessions, settings, keyring, 601, text="Обычное сообщение", message_id=14)
    await drain()
    assert await screen() == active
    assert {9, 11, 12, 13, 14}.issubset(deletions()) and receipt_id not in deletions()
    assert deletions().count(first["message_id"]) == deletions().count(second["message_id"]) == 1
    assert len(keyboard_removals()) == 1

    async with sessions() as session, session.begin():
        await circles_bot.handle(session, settings, keyring, SimpleNamespace(created_at=utcnow()), {"message": {
            "chat": {"type": "private", "id": 601}, "from": {"id": 601}, "message_id": 15,
            "photo": [{"file_id": "fixture"}],
        }})
    await drain()
    assert (await screen()) == active and 15 in deletions()

    previous = await screen()
    errors["sendMessage"] = "telegram_forbidden"
    await tap(sessions, settings, keyring, 601, text="/start@CirclesBot", message_id=16)
    await drain()
    assert (await screen())["message_id"] == previous["message_id"]
    assert previous["message_id"] not in deletions() and 16 in deletions()

    offset = len(calls)
    await tap(sessions, settings, keyring, 601, text="/start@CirclesBot", message_id=17)
    await drain()
    assert (await screen())["message_id"] != previous["message_id"]
    assert [(method, payload.get("message_id")) for method, payload in calls[offset:]] == [
        ("deleteMessage", 17), ("sendMessage", None), ("deleteMessage", previous["message_id"]),
    ]

    await legacy_screen(602, {"message_id": 89})
    errors["remove_keyboard"] = True
    await tap(sessions, settings, keyring, 602, text="/menu")
    await drain()
    original = await screen(602)
    assert original["message_id"] != 89 and not original.get("reply_keyboard_removed")
    async with sessions() as session:
        attempt = await session.get(Outbox, original["reply_keyboard_remove_id"])
        assert attempt.status == "unknown"
    await tap(sessions, settings, keyring, 602, text="/catalog")
    await drain()
    assert (await screen(602))["reply_keyboard_remove_id"] == attempt.id
    assert len(keyboard_removals()) == 2


async def test_admin_purchase_totals_include_groups_beyond_popular_limit(app):
    sessions, settings, _ = context(app)
    app.include_router(router)
    async with sessions() as session:
        customer = Customer(telegram_id=372, is_test=True)
        pack = Pack(kind="views", units=1, price_cents=100, published=True)
        session.add_all([customer, pack])
        await session.flush()
        for units in range(1, 33):
            stars = units % 2 == 0
            session.add(Order(customer_id=customer.id, pack_id=pack.id, kind="views", units=units,
                              provider="telegram_stars" if stars else "crypto_pay",
                              price_cents=None if stars else 100, stars_amount=2 if stars else None,
                              status="paid", is_test=True, expires_at=utcnow()))
        session.add(Order(customer_id=customer.id, pack_id=pack.id, kind="views", units=1, price_cents=100,
                          status="review", is_test=True, expires_at=utcnow()))
        await session.commit()

    from gramly_partners.circles_analytics_collect import publish_purchase_summary, roll_finance
    async with sessions() as session, session.begin():
        await roll_finance(session, utcnow())
    async with sessions() as session, session.begin():
        await publish_purchase_summary(session, "complete", utcnow())

    headers = {"X-Gramly-Partners-Admin-Secret": settings.admin_proxy_secret,
               "X-Authentik-Username": "operator", "X-Authentik-Groups": "gramly-owners"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 8090)),
                                base_url=settings.admin_origin) as client:
        ledger = (await client.get("/api/admin/v1/partners/circles/purchases?is_test=true", headers=headers)).json()
    assert len(ledger["popular"]) == 30
    assert ledger["paid"] == 32
    assert ledger["review"] == 1
    assert Decimal(ledger["revenue_usd"]) == 16
    assert ledger["revenue_stars"] == 32


async def test_admin_categories_are_dynamic_and_filter_storefront(app):
    sessions, settings, keyring = context(app)
    app.include_router(router)
    first, author_id, *_ = await catalog(sessions)
    headers = {"X-Gramly-Partners-Admin-Secret": settings.admin_proxy_secret,
               "X-Authentik-Username": "operator", "X-Authentik-Groups": "gramly-owners",
               "X-Gramly-Admin-Request": "1", "Origin": settings.admin_origin}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 8090)),
                                base_url=settings.admin_origin) as client:
        root = "/api/admin/v1/partners/circles"
        assert (await client.get(root + "/categories")).status_code == 403
        categories = (await client.get(root + "/categories", headers=headers)).json()["items"]
        assert {item["id"] for item in categories} == {"female", "male", "alt"}
        created = await client.post(root + "/categories",
            headers={**headers, "Idempotency-Key": "category-new-001"}, json={"name": "Косплей"})
        assert created.status_code == 200, created.text
        new = created.json()
        replay = await client.post(root + "/categories",
            headers={**headers, "Idempotency-Key": "category-new-001"}, json={"name": "Косплей"})
        assert replay.json() == new
        duplicate = await client.post(root + "/categories",
            headers={**headers, "Idempotency-Key": "category-new-002"}, json={"name": "КОСПЛЕЙ"})
        assert duplicate.status_code == 409
        async with sessions() as session:
            row = await session.get(Author, author_id)
            payload = {"name": row.name, "gender": new["id"], "teaser": row.teaser, "profile": row.profile,
                       "published": row.published}
        saved = await client.put(f"{root}/authors/{author_id}",
            headers={**headers, "Idempotency-Key": "category-author-1"}, json=payload)
        assert saved.status_code == 200 and saved.json()["gender"] == new["id"]
    await tap(sessions, settings, keyring, 873, "alt_feed")
    async with sessions() as session:
        user = await session.scalar(select(Customer).where(Customer.telegram_id == 873))
        assert user.gender == "alt"
    await tap(sessions, settings, keyring, 873, "filter:" + new["id"])
    async with sessions() as session:
        user = await session.scalar(select(Customer).where(Customer.telegram_id == 873))
        assert user.gender == new["id"]
