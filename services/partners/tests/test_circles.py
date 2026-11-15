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
        assert inviter.opted_in
        assert inviter.idle_due == inviter.last_activity_at + timedelta(minutes=3)
        assert inviter.daily_due == circles_bot.next_scheduled_notice(inviter.last_activity_at)
    await tap(sessions, settings, keyring, 302, text=f"/start ref_{inviter.id}")
    await tap(sessions, settings, keyring, 302, f"clip:{clip}")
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
    at = day - timedelta(hours=1)
    async with sessions() as session, session.begin():
        user = await circles_bot.customer(session, {"id": 301}, settings.payment_environment == "test", at, "")
        user.idle_due = None
        assert user.daily_due == day
    for next_hour in (14, 18, 22, 10):
        monkeypatch.setattr(circles_notices, "utcnow", lambda: day)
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

    class Storage:
        def upload_fileobj(self, stream, *args, **kwargs):
            assert stream.read() == b"test-video"

        def close(self):
            pass

    monkeypatch.setattr(media, "validate_video", validated)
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
        ledger = await client.get(f"{root}/circles/purchases?is_test=true", headers=headers)
        assert ledger.json()["paid"] == 0
    async with sessions() as session:
        row = await session.get(Clip, clip.json()["id"])
        assert row.published_at and row.sort_order == 42
        assert Decimal(str(ledger.json()["revenue_usd"])) == 0
