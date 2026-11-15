import asyncio
import json
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select

from gramly_partners import circles_bot, circles_notices, circles_payments, media, payments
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
from gramly_partners.crypto import TokenKeyring
from gramly_partners.models import Media, Outbox, utcnow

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


async def tap(sessions, settings, keyring, actor, action=None, *, text="/start"):
    user = {"id": actor, "username": f"reader{actor}", "first_name": "Reader"}
    message = {"chat": {"type": "private", "id": actor}, "from": user, "text": text, "message_id": 17}
    payload = {"message": message} if action is None else {
        "callback_query": {"from": user, "message": message, "id": "callback", "data": f"circles:{action}"},
    }
    async with sessions() as session, session.begin():
        await circles_bot.handle(session, settings, keyring, SimpleNamespace(created_at=utcnow()), payload)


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


async def test_native_menu_and_separate_storefront_cards(app):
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
        welcome, authors, profile, feed, tasks, shop = messages
        keyboard = welcome["reply_markup"]["keyboard"]
        assert [len(row) for row in keyboard] == [1, 2, 2, 1]
        assert keyboard[0][0]["style"] == keyboard[-1][0]["style"] == "success"
        assert len({button["icon_custom_emoji_id"] for row in keyboard for button in row}) == 6
        assert welcome["reply_markup"]["is_persistent"] and "Reader" in welcome["text"]
        assert welcome["text"].count("<tg-emoji ") == 5
        assert "Teaser" in authors["text"] and "Full profile" not in authors["text"]
        assert authors["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"circles:reveal:{author}"
        assert "Баланс" in profile["text"] and "Настройка ленты" in feed["text"]
        assert "выполнено 0/1" in tasks["text"] and "Оплата через Crypto Pay" in shop["text"]
        assert shop["reply_markup"]["inline_keyboard"][-1][0]["style"] == "primary"
        assert rows[-1].method == "deleteMessage"
        assert json.loads(keyring.decrypt(rows[-1].payload_ciphertext))["message_id"] == 17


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
            assert amount == "7.50" and "10 просмотров" in title and ttl > 0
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
        assert await session.scalar(select(func.count()).select_from(Order)) == 1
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
        assert buttons[-1][0]["style"] == "success"
        message_edit = await session.scalar(select(Outbox).where(Outbox.method == "editMessageReplyMarkup")
                                            .order_by(Outbox.id.desc()).limit(1))
        edited = json.loads(keyring.decrypt(message_edit.payload_ciphertext))
        assert edited["message_id"] == 17
        assert edited["reply_markup"]["inline_keyboard"][0][1]["text"] == "1"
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


async def test_scheduled_reminders_follow_moscow_slots(app, monkeypatch):
    sessions, settings, keyring = context(app)
    day = datetime(2026, 11, 16, 10, tzinfo=circles_bot.MOSCOW)
    settings.circles_direct_sales = settings.circles_reactivation_enabled = True
    async with sessions() as session, session.begin():
        session.add(NoticeConfig(id=1, enabled=True, interval_hours=4, message="Загляни в кружочки"))
        user = await circles_bot.customer(session, {"id": 301}, settings.payment_environment == "test",
                                          day - timedelta(hours=5), "", direct=True)
        assert user.opted_in and user.idle_due == user.last_activity_at + timedelta(minutes=3)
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
        saved = await client.put(author_url, headers={**headers, "Idempotency-Key": "author-photo-2"},
                                 json={**fields, "resale_allowed": True})
        assert saved.status_code == 200 and saved.json()["photo_url"], saved.text
        removed = await client.put(author_url, headers={**headers, "Idempotency-Key": "author-photo-3"},
                                   json={**fields, "resale_allowed": True, "photo_id": None})
        assert removed.status_code == 200 and removed.json()["photo_url"] is None
        policy = await client.put(f"{root}/circles/notifications", headers={**headers, "Idempotency-Key": "notice-0001"},
                                  json={"enabled": True, "interval_hours": 3, "message": "Вернись"})
        assert policy.status_code == 200 and policy.json()["interval_hours"] == 3
        ledger = await client.get(f"{root}/circles/purchases?is_test=true", headers=headers)
        assert ledger.json()["paid"] == 0
    async with sessions() as session:
        row = await session.get(Clip, clip.json()["id"])
        assert row.published_at and row.sort_order == 42
        assert Decimal(str(ledger.json()["revenue_usd"])) == 0


async def test_direct_store_trials_and_immutable_purchases(app):
    sessions, settings, keyring = context(app)
    settings.circles_direct_sales = settings.circles_direct_checkout_enabled = True
    first, author_id, _, task = await catalog(sessions)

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
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 3
        assert await session.scalar(select(func.count()).select_from(TaskClaim)) == 0
        messages = [json.loads(keyring.decrypt(row.payload_ciphertext)) for row in
                    await session.scalars(select(Outbox).where(Outbox.method == "sendMessage"))]
        assert any("3 бесплатных кружка" in msg["text"] for msg in messages)
        assert any("Купить кружок и контакт" in msg["text"] for msg in messages)
        assert all("PrivateContact" not in msg["text"] for msg in messages)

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

    fourth, fifth = other[2], other[3]
    single = await checkout("clip", fourth)
    await settle(single, 812)
    await tap(sessions, settings, keyring, 301, f"offer:clip:{fourth}")
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ClipAccess)) == 4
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
        assert await session.scalar(select(func.count()).select_from(Order).where(Order.status == "paid")) == 2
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
    await tap(sessions, settings, keyring, 301, f"authors:{first}")
    await tap(sessions, settings, keyring, 301, f"authors:{second}")
    async with sessions() as session:
        edits = [json.loads(keyring.decrypt(row.payload_ciphertext)) for row in
                 await session.scalars(select(Outbox).where(Outbox.method == "editMessageText").order_by(Outbox.id))]
        assert len(edits) == 2 and all(item["message_id"] == 17 for item in edits)
        assert "Second preview" in edits[0]["text"] and "Анкеты закончились" in edits[1]["text"]


async def test_reactivation_skips_recent_activity_blocked_chats_and_duplicates(app, monkeypatch):
    sessions, settings, keyring = context(app)
    settings.circles_direct_sales = settings.circles_reactivation_enabled = True
    slot = datetime(2026, 11, 16, 13, tzinfo=circles_bot.MOSCOW)
    monkeypatch.setattr(circles_notices, "utcnow", lambda: slot)
    async with sessions() as session, session.begin():
        session.add(NoticeConfig(id=1, enabled=True, interval_hours=3, message="Вернись"))
        for ident, hours, blocked in ((301, 4, False), (302, 2, False), (303, 4, True)):
            user = await circles_bot.customer(session, {"id": ident}, True, slot - timedelta(hours=hours), "", direct=True)
            user.delivery_blocked, user.idle_due = blocked, None
            user.daily_due = slot.replace(hour=14)
    assert await circles_notices.tick(sessions, settings, keyring)
    assert await circles_notices.tick(sessions, settings, keyring)
    assert not await circles_notices.tick(sessions, settings, keyring)
    async with sessions() as session:
        rows = list(await session.scalars(select(Outbox).where(Outbox.circles_notice)))
        assert [row.chat_id for row in rows] == [301]
        assert json.loads(keyring.decrypt(rows[0].payload_ciphertext))["text"] == "Вернись"
