"""Buyer flow against its dedicated disposable PostgreSQL; no provider calls."""
import asyncio
import json
import os
from datetime import timedelta
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_partners import bot, buyer, payments
from gramly_partners.buyer_models import BuyerGrant
from gramly_partners.config import Settings
from gramly_partners.content_models import BundleAssignment, BundleMedia, ContentCycle, ContentNotification
from gramly_partners.crypto import TokenKeyring
from gramly_partners.models import (
    Base,
    CatalogItem,
    Faq,
    InboxEvent,
    LedgerEntry,
    ManagedBot,
    Media,
    Outbox,
    Owner,
    Program,
    ProgramAssignment,
    Sale,
    utcnow,
)
from gramly_partners.payment_models import FinanceSettings, PaymentDomainEvent, PaymentOrder


@pytest_asyncio.fixture
async def store():
    url = os.environ.get("PARTNERS_BUYER_TEST_DATABASE_URL") or os.environ.get("PARTNERS_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("Dedicated buyer test PostgreSQL required")
    parts = urlsplit(url.replace("postgresql+asyncpg://", "postgresql://"))
    if parts.path != "/gramly_partners_buyer_test":
        pytest.skip("Buyer destructive fixture requires gramly_partners_buyer_test")
    assert parts.hostname in {"127.0.0.1", "localhost", "postgres"}
    assert parts.port == 5432 if parts.hostname == "postgres" else parts.port is not None and 0 < parts.port < 65536
    settings = Settings(database_url=url, interface_bot_token="fake-central-merchant",
        token_encryption_keys=json.dumps({"1": Fernet.generate_key().decode()}),
        payment_environment="live", stars_enabled=True, crypto_pay_enabled=True,
        crypto_pay_api_base_url="https://pay.crypt.bot", crypto_pay_api_token="fake-crypto-token",
        payment_support_username="test_support", payment_terms_url="https://example.test/terms")
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    engine = create_async_engine(url, pool_size=4, max_overflow=0)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add_all([Owner(id=1, telegram_id=101), Program(id=1, slug="circles", name="Кружки", is_available=True)])
        await session.flush()
        session.add(ManagedBot(id=1, owner_id=1, telegram_id=777777, program_id=1, status="active",
                               token_ciphertext=keys.encrypt("fake-client-token")))
        await session.flush()
        session.add(ProgramAssignment(id=1, bot_id=1, program_id=1))
        session.add(FinanceSettings(id=1, stars_usd_rate="0.013"))
        await session.flush()
        session.add(ContentCycle(id=1, instance_id=1, cycle_key="activation", boundary_at=utcnow(), target=15))
        await session.flush()
        await add_bundle(session, 1)
    yield settings, keys, sessions
    await engine.dispose()


async def add_bundle(session, number, *, assigned=True, state="published", price=1000):
    media_id = f"00000000-0000-0000-0000-{number:012d}"
    session.add(Media(id=media_id, storage_key=f"synthetic/{number}", size_bytes=100, uploaded_by="fixture"))
    await session.flush()
    session.add(CatalogItem(id=number, program_id=1, title=f"<Author & {number}>", description="<private> & content",
                            media_id=media_id, state=state, price_cents=price))
    await session.flush()
    session.add(BundleMedia(catalog_item_id=number, media_id=media_id, position=0))
    if assigned:
        session.add(BundleAssignment(instance_id=1, bundle_id=number, cycle_id=1, publication_version=1))
    await session.flush()


def inbound(value="/start", *, actor=303, chat_id=303, chat_type="private", number=10, bot_id=1):
    message = {"from": {"id": actor, "username": "buyer"}, "chat": {"id": chat_id, "type": chat_type},
               "text": value}
    update = ({"callback_query": {"id": f"callback-{number}", "from": message["from"],
                                  "message": message, "data": value}}
              if value.startswith(("buyer:", "notice:")) else {"message": message})
    return InboxEvent(bot_id=bot_id, source_key=f"client:{bot_id}", update_id=number,
                      actor_telegram_id=actor, payload_ciphertext="fixture"), update


async def interact(store, value="/start", **kwargs):
    settings, keys, sessions = store
    event, update = inbound(value, **kwargs)
    async with sessions() as session, session.begin():
        return await buyer.handle(session, settings, keys, event, update)


async def messages(store):
    _, keys, sessions = store
    async with sessions() as session:
        return [(row, json.loads(keys.decrypt(row.payload_ciphertext)))
                for row in await session.scalars(select(Outbox).order_by(Outbox.id))]


async def paid_order(store, *, actor=303):
    settings, keys, sessions = store
    async with sessions() as session, session.begin():
        order = await payments.create_order(session, bot_id=1, buyer_telegram_id=actor, bundle_id=1,
            provider="telegram_stars", settings=settings, idempotency_key=f"fixture-order-{actor}")
    async with sessions() as session, session.begin():
        await payments.process_update(session, settings, keys, {"message": {"from": {"id": actor},
            "successful_payment": {"invoice_payload": order.id, "currency": "XTR",
                "total_amount": int(order.expected_amount), "telegram_payment_charge_id": f"charge-{actor}"}}},
            ingress_is_test=settings.payment_environment == "test")
    return order


@pytest.mark.parametrize("value", ["/start", "buyer:catalog"])
@pytest.mark.parametrize("actor,chat_id,chat_type", [(303, 303, "group"), (303, 404, "private"),
                                                    (0, 0, "private"), (True, True, "private"),
                                                    (1, True, "private"), (2**63, 2**63, "private")])
async def test_private_buyer_boundary_produces_no_responses(store, value, actor, chat_id, chat_type):
    assert not await interact(store, value, actor=actor, chat_id=chat_id, chat_type=chat_type)
    assert await messages(store) == []


@pytest.mark.parametrize("state", ["paused", "detached", "error"])
async def test_inactive_bot_has_no_buyer_response(store, state):
    _, _, sessions = store
    async with sessions() as session, session.begin():
        (await session.get(ManagedBot, 1)).status = state
    assert not await interact(store)
    assert await messages(store) == []


async def test_missing_current_instance_and_wrong_envelope_produce_no_response(store):
    settings, keys, sessions = store
    event, update = inbound("buyer:catalog")
    async with sessions() as session, session.begin():
        event.actor_telegram_id = 404
        assert not await buyer.handle(session, settings, keys, event, update)
        event.actor_telegram_id, event.source_key = 303, "owner"
        assert not await buyer.handle(session, settings, keys, event, update)
        event.source_key = "client:1"
        assert not await buyer.handle(session, settings, keys, event, {"callback_query": {"message": "invalid"}})
        (await session.get(ProgramAssignment, 1)).ended_at = utcnow()
        await session.flush()
        assert not await buyer.handle(session, settings, keys, event, update)
    assert await messages(store) == []


async def test_menu_profile_faq_support_and_preference_ack_are_honest(store):
    _, _, sessions = store
    async with sessions() as session, session.begin():
        session.add(Faq(question="<question>", answer="<answer> & details"))
    for value in ("/start", "buyer:profile", "buyer:faq", "buyer:support", "/stop", "/notifications@bot on", "notice:off"):
        assert await interact(store, value)
    texts = [payload["text"] for row, payload in await messages(store) if row.method == "sendMessage"]
    assert "Каталог" in json.dumps((await messages(store))[0][1], ensure_ascii=False)
    assert any("Кошелёк и пакеты просмотров пока недоступны" in value for value in texts)
    assert any("&lt;question&gt;" in value and "&lt;answer&gt;" in value for value in texts)
    assert any("@test_support" in value and "https://example.test/terms" in value for value in texts)
    assert sum("Напоминания отключены" in value for value in texts) == 2
    assert sum("Напоминания включены" in value for value in texts) == 1


async def test_catalog_is_assigned_published_bounded_and_escaped(store):
    _, _, sessions = store
    async with sessions() as session, session.begin():
        for number in range(2, 8):
            await add_bundle(session, number)
        await add_bundle(session, 8, assigned=False)
        await add_bundle(session, 9, state="draft")
    await interact(store, "buyer:catalog")
    payload = (await messages(store))[-1][1]
    assert "&lt;Author &amp; 1&gt;" in payload["text"] and "<Author" not in payload["text"]
    rows = payload["reply_markup"]["inline_keyboard"]
    bundles = [button["callback_data"] for row in rows for button in row if button["callback_data"].startswith("buyer:bundle:")]
    assert bundles == [f"buyer:bundle:{number}" for number in range(1, 6)]
    assert any(button["callback_data"] == "buyer:catalog:1" for row in rows for button in row)
    await interact(store, "buyer:catalog:1")
    assert "Author &amp; 8" not in (await messages(store))[-1][1]["text"]
    for value in ("buyer:bundle:8", "buyer:bundle:9", "buyer:buy:crypto_pay:8", "buyer:buy:rub_mock:1"):
        await interact(store, value)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PaymentOrder)) == 0


async def test_missing_price_or_crypto_provider_hide_checkout_despite_legacy_stars_flag(store):
    settings, _, sessions = store
    settings.crypto_pay_enabled = False
    await interact(store, "buyer:bundle:1")
    payload = (await messages(store))[-1][1]
    assert "Приём оплаты пока не настроен" in payload["text"]
    assert all(not button["callback_data"].startswith("buyer:buy:")
               for row in payload["reply_markup"]["inline_keyboard"] for button in row)
    async with sessions() as session, session.begin():
        settings.crypto_pay_enabled = True
        (await session.get(CatalogItem, 1)).price_cents = None
    await interact(store, "buyer:bundle:1")
    assert "покупка недоступна" in (await messages(store))[-1][1]["text"]


async def test_buyer_checkout_excludes_stars_even_when_legacy_runtime_flag_and_rate_are_enabled(store):
    settings, _, sessions = store
    assert settings.stars_enabled and payments.enabled(settings, "telegram_stars")
    await interact(store, "buyer:bundle:1")
    payload = (await messages(store))[-1][1]
    checkout = [button["callback_data"] for row in payload["reply_markup"]["inline_keyboard"] for button in row
                if button["callback_data"].startswith("buyer:buy:")]
    assert checkout == ["buyer:buy:crypto_pay:1"]
    await interact(store, "buyer:buy:telegram_stars:1")
    assert "Способ оплаты недоступен" in (await messages(store))[-1][1]["text"]
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PaymentOrder)) == 0


async def test_buyer_checkout_reuses_inbound_order_and_waits_for_verified_payment(store):
    settings, keys, sessions = store
    for _ in range(2):
        await interact(store, "buyer:buy:crypto_pay:1", number=90)
    async with sessions() as session:
        orders = list(await session.scalars(select(PaymentOrder)))
        assert len(orders) == 1 and orders[0].buyer_telegram_id == 303 and orders[0].instance_id == 1
        assert orders[0].status == "queued" and orders[0].provider == "crypto_pay" and not orders[0].is_test
        assert await session.scalar(select(func.count()).select_from(Sale)) == 0
        assert await session.scalar(select(func.count()).select_from(BuyerGrant)) == 0
    payload = (await messages(store))[-1][1]
    assert "Счёт готовится" in payload["text"]
    assert payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"pay:{orders[0].id}"
    class Gateway:
        async def create_invoice(self, amount, payload, title, ttl):
            assert amount == "10.00" and payload == payments.CRYPTO_PAY_PAYLOAD_PREFIX + orders[0].id
            return {"invoice_id": 818, "status": "active", "bot_invoice_url": "https://t.me/$fake"}

        async def invoices(self, **kwargs):
            assert kwargs["invoice_id"] == "818"
            return [{"invoice_id": 818, "payload": payments.CRYPTO_PAY_PAYLOAD_PREFIX + orders[0].id,
                "status": "paid", "currency_type": "fiat", "fiat": "USD", "amount": "10.00",
                "paid_asset": "USDT", "paid_amount": "10", "paid_usd_rate": "1",
                "fee_asset": "USDT", "fee_amount": "0.30"}]
    gateway = Gateway()
    assert await payments._invoice_step(sessions, settings, None, gateway, keys)
    async with sessions() as session, session.begin():
        assert await session.scalar(select(func.count()).select_from(Sale)) == 0
        row = await session.get(PaymentOrder, orders[0].id)
        assert row.status == "pending"
        row.due_at = utcnow()
    assert await payments._invoice_step(sessions, settings, None, gateway, keys)
    await interact(store, "buyer:buy:crypto_pay:1", number=92)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PaymentOrder)) == 1
        assert await session.scalar(select(func.count()).select_from(BuyerGrant)) == 0
    assert "Оплата подтверждена" in (await messages(store))[-1][1]["text"]
    assert await buyer.tick(sessions, settings, keys)
    async with sessions() as session:
        assert (await session.scalar(select(BuyerGrant))).order_id == orders[0].id
    async with sessions() as session, session.begin():
        (await session.scalar(select(BuyerGrant))).revoked_at = utcnow()
    await interact(store, "buyer:buy:crypto_pay:1", number=93)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PaymentOrder)) == 2


@pytest.mark.parametrize("entry", ["buyer:bundle:1", "buyer:buy:crypto_pay:1"])
async def test_owned_current_bundle_never_offers_or_creates_another_charge(store, entry):
    settings, keys, sessions = store
    await paid_order(store)
    assert await buyer.tick(sessions, settings, keys)
    await interact(store, entry, number=91)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PaymentOrder)) == 1
    payload = (await messages(store))[-1][1]
    assert all(not button.get("callback_data", "").startswith("buyer:buy:")
               for row in payload.get("reply_markup", {}).get("inline_keyboard", []) for button in row)
    assert (any(button.get("callback_data", "").startswith("buyer:deliver:")
                for row in payload.get("reply_markup", {}).get("inline_keyboard", []) for button in row)
            or sum(row.method == "sendVideoNote" for row, _ in await messages(store)) == 2)


async def test_distinct_buy_callbacks_reuse_one_active_invoice(store):
    _, _, sessions = store
    await interact(store, "buyer:buy:crypto_pay:1", number=101)
    await interact(store, "buyer:buy:crypto_pay:1", number=102)
    async with sessions() as session:
        orders = list(await session.scalars(select(PaymentOrder)))
        assert len(orders) == 1
    links = [payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
             for row, payload in await messages(store) if row.method == "sendMessage"]
    assert links == [f"pay:{orders[0].id}"] * 2


@pytest.mark.parametrize("state", ["queued", "pending", "creating", "invoice_unknown"])
async def test_unresolved_invoice_is_reused_even_after_local_expiry(store, state):
    _, _, sessions = store
    await interact(store, "buyer:buy:crypto_pay:1", number=101)
    async with sessions() as session, session.begin():
        order = await session.scalar(select(PaymentOrder))
        order.status, order.expires_at = state, utcnow() - timedelta(hours=1)
    await interact(store, "buyer:buy:crypto_pay:1", number=102)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PaymentOrder)) == 1
    assert (await messages(store))[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"pay:{order.id}"


@pytest.mark.parametrize("state", ["expired", "cancelled", "refunded"])
async def test_known_terminal_order_does_not_permanently_block_new_purchase(store, state):
    _, _, sessions = store
    await interact(store, "buyer:buy:crypto_pay:1", number=101)
    async with sessions() as session, session.begin():
        (await session.scalar(select(PaymentOrder))).status = state
    await interact(store, "buyer:buy:crypto_pay:1", number=102)
    async with sessions() as session:
        orders = list(await session.scalars(select(PaymentOrder)))
        assert len(orders) == 2 and sum(order.status == "queued" for order in orders) == 1


async def test_concurrent_distinct_buy_callbacks_serialize_before_checking_existing_orders(store, monkeypatch):
    _, _, sessions = store
    first_at_create, second_at_instance, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_create, original_instance = payments.create_order, buyer._instance
    creates = []

    async def gated_create(*args, **kwargs):
        creates.append(kwargs["idempotency_key"])
        if len(creates) == 1:
            first_at_create.set()
            await release.wait()
        return await original_create(*args, **kwargs)

    async def observed_instance(*args, **kwargs):
        instance = await original_instance(*args, **kwargs)
        if asyncio.current_task().get_name() == "buyer-second":
            second_at_instance.set()
        return instance

    monkeypatch.setattr(payments, "create_order", gated_create)
    monkeypatch.setattr(buyer, "_instance", observed_instance)
    first = asyncio.create_task(interact(store, "buyer:buy:crypto_pay:1", number=101), name="buyer-first")
    second = None
    try:
        await asyncio.wait_for(first_at_create.wait(), 2)
        second = asyncio.create_task(interact(store, "buyer:buy:crypto_pay:1", number=102), name="buyer-second")
        await asyncio.wait_for(second_at_instance.wait(), 2)
        release.set()
        assert all(await asyncio.wait_for(asyncio.gather(first, second), 3))
    finally:
        release.set()
        await asyncio.gather(*[task for task in (first, second) if task is not None], return_exceptions=True)
    assert len(creates) == 1
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(PaymentOrder)) == 1


@pytest.mark.parametrize("change", ["revoked", "refunded", "version", "archive", "realm"])
async def test_invalid_old_entitlement_does_not_open_old_content_or_block_truthful_checkout(store, change):
    settings, keys, sessions = store
    order = await paid_order(store)
    assert await buyer.tick(sessions, settings, keys)
    async with sessions() as session, session.begin():
        if change == "revoked":
            (await session.scalar(select(BuyerGrant))).revoked_at = utcnow()
        elif change == "refunded":
            await payments.process_update(session, settings, keys, {"message": {"from": {"id": 303},
                "refunded_payment": {"invoice_payload": order.id, "currency": "XTR",
                    "total_amount": int(order.expected_amount), "telegram_payment_charge_id": "charge-303"}}},
                ingress_is_test=False)
        elif change == "version":
            (await session.get(CatalogItem, 1)).publication_version = 2
            (await session.scalar(select(BundleAssignment))).publication_version = 2
        elif change == "archive":
            (await session.get(CatalogItem, 1)).state = "archived"
        else:
            settings.payment_environment = "test"
            settings.crypto_pay_api_base_url = "https://testnet-pay.crypt.bot"
    await interact(store, "buyer:buy:crypto_pay:1", number=103)
    async with sessions() as session:
        orders = list(await session.scalars(select(PaymentOrder)))
        assert len(orders) == (1 if change == "archive" else 2)
        fresh = [row for row in orders if row.id != order.id]
        if fresh:
            assert fresh[0].status == "queued" and fresh[0].provider == "crypto_pay"
            assert fresh[0].publication_version == (2 if change == "version" else 1)
            assert fresh[0].is_test == (change == "realm")
    assert sum(row.method == "sendVideoNote" for row, _ in await messages(store)) == 1
    assert "уже куплен" not in (await messages(store))[-1][1]["text"]


@pytest.mark.parametrize("change", ["buyer", "realm", "version", "instance"])
async def test_active_invoice_reuse_never_crosses_buyer_realm_version_or_instance(store, change):
    settings, _, sessions = store
    await interact(store, "buyer:buy:crypto_pay:1", number=101)
    async with sessions() as session, session.begin():
        if change == "realm":
            settings.payment_environment = "test"
            settings.crypto_pay_api_base_url = "https://testnet-pay.crypt.bot"
        elif change == "version":
            (await session.get(CatalogItem, 1)).publication_version = 2
            (await session.scalar(select(BundleAssignment))).publication_version = 2
        elif change == "instance":
            (await session.get(ProgramAssignment, 1)).ended_at = utcnow()
            session.add(ProgramAssignment(id=2, bot_id=1, program_id=1))
            await session.flush()
            session.add(ContentCycle(id=2, instance_id=2, cycle_key="activation", boundary_at=utcnow(), target=15))
            await session.flush()
            session.add(BundleAssignment(instance_id=2, bundle_id=1, cycle_id=2, publication_version=1))
    actor = 404 if change == "buyer" else 303
    await interact(store, "buyer:buy:crypto_pay:1", number=102, actor=actor, chat_id=actor)
    async with sessions() as session:
        orders = list(await session.scalars(select(PaymentOrder)))
        assert len(orders) == 2
        assert len({(row.buyer_telegram_id, row.is_test, row.publication_version, row.instance_id) for row in orders}) == 2


async def test_verified_receipt_consumer_is_atomic_idempotent_and_buyer_bound(store):
    settings, keys, sessions = store
    order = await paid_order(store)
    assert sum(await asyncio.gather(buyer.tick(sessions, settings, keys), buyer.tick(sessions, settings, keys))) == 1
    rows = await messages(store)
    assert len(rows) == 2 and all(row.bot_id == 1 and row.chat_id == 303 for row, _ in rows)
    media_payload = [payload for row, payload in rows if row.method == "sendVideoNote"][0]
    async with sessions() as session:
        grant = await session.scalar(select(BuyerGrant))
        assert grant.order_id == order.id and grant.instance_id == 1 and not grant.is_test
        assert (await session.scalar(select(PaymentDomainEvent))).status == "done"
        media = await buyer.media_for_delivery(session, settings, await session.get(ManagedBot, 1), 303, media_payload)
        assert media and media.id == media_payload["media_id"]
    async with sessions() as session, session.begin():
        (await session.scalar(select(PaymentDomainEvent))).status = "pending"
    assert await buyer.tick(sessions, settings, keys)
    assert len(await messages(store)) == 2
    await interact(store, "buyer:purchases", actor=404, chat_id=404)
    assert "пока нет" in (await messages(store))[-1][1]["text"]
    await interact(store, "buyer:purchases")
    assert any(button["callback_data"] == f"buyer:deliver:{grant.id}"
               for row in (await messages(store))[-1][1]["reply_markup"]["inline_keyboard"] for button in row)


async def test_storefront_cutover_preserves_legacy_purchase_retrieval(store):
    settings, keys, sessions = store
    await paid_order(store)
    settings.circles_enabled = True
    assert await buyer.tick(sessions, settings, keys)
    async with sessions() as session, session.begin():
        grant = await session.scalar(select(BuyerGrant))
        event, update = inbound("/purchases")
        await bot.client_event(session, settings, keys, event, update)
        event, update = inbound(f"buyer:deliver:{grant.id}", number=11)
        await bot.client_event(session, settings, keys, event, update)
    rows = await messages(store)
    assert rows[-1][0].method == "sendVideoNote" and rows[-1][1]["grant_id"] == grant.id


@pytest.mark.parametrize("change", ["detach", "token", "archive", "republish", "switch", "realm", "pending"])
async def test_unavailable_delivery_preserves_finances_and_alerts_once(store, change):
    settings, keys, sessions = store
    order = await paid_order(store)
    async with sessions() as session, session.begin():
        if change == "detach":
            (await session.get(ManagedBot, 1)).status = "detached"
        elif change == "token":
            (await session.get(ManagedBot, 1)).token_ciphertext = None
        elif change == "archive":
            (await session.get(CatalogItem, 1)).state = "archived"
        elif change == "republish":
            (await session.get(CatalogItem, 1)).publication_version = 2
        elif change == "switch":
            (await session.get(ProgramAssignment, 1)).ended_at = utcnow()
            session.add(ProgramAssignment(id=2, bot_id=1, program_id=1))
        elif change == "realm":
            settings.payment_environment = "test"
        else:
            (await session.get(PaymentOrder, order.id)).status = "queued"
    assert await buyer.tick(sessions, settings, keys)
    async with sessions() as session, session.begin():
        assert await session.scalar(select(func.count()).select_from(BuyerGrant)) == 0
        assert await session.scalar(select(func.count()).select_from(Sale)) == 1
        assert await session.scalar(select(func.count()).select_from(LedgerEntry)) == 1
        assert await session.scalar(select(func.count()).select_from(ContentNotification)) == 1
        (await session.scalar(select(PaymentDomainEvent))).status = "pending"
    assert await buyer.tick(sessions, settings, keys)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentNotification)) == 1
    assert await messages(store) == []


async def test_paid_purchase_during_pause_retains_grant_without_sends_and_resumes_retrieval(store):
    settings, keys, sessions = store
    order = await paid_order(store)
    async with sessions() as session, session.begin():
        (await session.get(ManagedBot, 1)).status = "paused"
    assert await buyer.tick(sessions, settings, keys)
    async with sessions() as session:
        grant = await session.scalar(select(BuyerGrant))
        assert grant.order_id == order.id and grant.revoked_at is None
        assert await session.scalar(select(func.count()).select_from(ContentNotification)) == 0
        assert (await session.scalar(select(Sale))).status == "confirmed"
        payload = {"chat_id": 303, "grant_id": grant.id, "media_id": "00000000-0000-0000-0000-000000000001"}
        assert await buyer.media_for_delivery(session, settings, await session.get(ManagedBot, 1), 303, payload) is None
    assert await messages(store) == []
    async with sessions() as session, session.begin():
        (await session.get(ManagedBot, 1)).status = "active"
    await interact(store, "buyer:purchases")
    assert any(button["callback_data"] == f"buyer:deliver:{grant.id}"
               for row in (await messages(store))[-1][1]["reply_markup"]["inline_keyboard"] for button in row)
    await interact(store, f"buyer:deliver:{grant.id}")
    assert sum(row.method == "sendVideoNote" for row, _ in await messages(store)) == 1
    async with sessions() as session:
        assert await buyer.media_for_delivery(session, settings, await session.get(ManagedBot, 1), 303, payload)


async def test_refund_revokes_grant_and_blocks_already_queued_media(store):
    settings, keys, sessions = store
    order = await paid_order(store)
    await buyer.tick(sessions, settings, keys)
    payload = [payload for row, payload in await messages(store) if row.method == "sendVideoNote"][0]
    async with sessions() as session, session.begin():
        await payments.process_update(session, settings, keys, {"message": {"from": {"id": 303},
            "refunded_payment": {"invoice_payload": order.id, "currency": "XTR",
                "total_amount": int(order.expected_amount), "telegram_payment_charge_id": "charge-303"}}},
            ingress_is_test=False)
    async with sessions() as session:
        assert await buyer.media_for_delivery(session, settings, await session.get(ManagedBot, 1), 303, payload) is None
    assert await buyer.tick(sessions, settings, keys)
    async with sessions() as session:
        assert (await session.scalar(select(BuyerGrant))).revoked_at is not None
        assert (await session.scalar(select(Sale))).status == "refunded"
    assert len(await messages(store)) == 2


async def test_refund_before_consumer_never_grants_or_sends_content(store):
    settings, keys, sessions = store
    order = await paid_order(store)
    async with sessions() as session, session.begin():
        await payments.process_update(session, settings, keys, {"message": {"from": {"id": 303},
            "refunded_payment": {"invoice_payload": order.id, "currency": "XTR",
                "total_amount": int(order.expected_amount), "telegram_payment_charge_id": "charge-303"}}},
            ingress_is_test=False)
    assert await buyer.tick(sessions, settings, keys)
    assert await buyer.tick(sessions, settings, keys)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(BuyerGrant)) == 0
        assert await session.scalar(select(func.count()).select_from(ContentNotification)) == 0
        assert (await session.scalar(select(Sale))).status == "refunded"
    assert await messages(store) == []


async def test_unverified_refund_event_does_not_revoke_a_paid_grant(store):
    settings, keys, sessions = store
    order = await paid_order(store)
    await buyer.tick(sessions, settings, keys)
    async with sessions() as session, session.begin():
        sale = await session.scalar(select(Sale))
        session.add(PaymentDomainEvent(order_id=order.id, sale_id=sale.id, kind="purchase_refunded"))
    await buyer.tick(sessions, settings, keys)
    async with sessions() as session:
        assert (await session.scalar(select(BuyerGrant))).revoked_at is None
        assert await session.scalar(select(func.count()).select_from(ContentNotification)) == 1


@pytest.mark.parametrize("change", ["buyer", "bot", "media", "realm", "archive", "version", "switch", "revoked", "paused", "payload", "oversized_grant", "wrong_chat"])
async def test_dispatch_revalidates_grant_media_and_active_instance(store, change):
    settings, keys, sessions = store
    await paid_order(store)
    await buyer.tick(sessions, settings, keys)
    payload = [payload for row, payload in await messages(store) if row.method == "sendVideoNote"][0]
    chat_id = 303
    async with sessions() as session, session.begin():
        bot = await session.get(ManagedBot, 1)
        if change == "buyer":
            chat_id, payload["chat_id"] = 404, 404
        elif change == "bot":
            bot = ManagedBot(id=99, owner_id=1, telegram_id=999999, program_id=1,
                             status="active", token_ciphertext=keys.encrypt("other-token"))
        elif change == "media":
            await add_bundle(session, 2, assigned=False)
            payload["media_id"] = "00000000-0000-0000-0000-000000000002"
        elif change == "realm":
            settings.payment_environment = "test"
        elif change == "archive":
            (await session.get(CatalogItem, 1)).state = "archived"
        elif change == "version":
            (await session.get(CatalogItem, 1)).publication_version = 2
        elif change == "switch":
            (await session.get(ProgramAssignment, 1)).ended_at = utcnow()
            session.add(ProgramAssignment(id=2, bot_id=1, program_id=1))
        elif change == "revoked":
            (await session.scalar(select(BuyerGrant))).revoked_at = utcnow()
        elif change == "paused":
            bot.status = "paused"
        elif change == "oversized_grant":
            payload["grant_id"] = 2**63
        elif change == "wrong_chat":
            payload["chat_id"] = 404
        else:
            payload["grant_id"] = True
        await session.flush()
        assert await buyer.media_for_delivery(session, settings, bot, chat_id, payload) is None


async def test_legacy_media_and_test_realm_are_checked_without_live_provider(store):
    settings, keys, sessions = store
    settings.payment_environment, settings.telegram_test_environment = "test", True
    async with sessions() as session, session.begin():
        await session.execute(delete(BundleMedia))
    await paid_order(store)
    await buyer.tick(sessions, settings, keys)
    payload = [payload for row, payload in await messages(store) if row.method == "sendVideoNote"][0]
    async with sessions() as session:
        assert (await session.scalar(select(BuyerGrant))).is_test
        bot = await session.get(ManagedBot, 1)
        assert await buyer.media_for_delivery(session, settings, bot, 303, payload)
        settings.payment_environment = "live"
        assert await buyer.media_for_delivery(session, settings, bot, 303, payload) is None


async def test_media_pages_are_bounded_and_allow_the_whole_bundle(store):
    settings, keys, sessions = store
    async with sessions() as session, session.begin():
        for number in range(2, 8):
            media_id = f"00000000-0000-0000-0000-{number:012d}"
            session.add(Media(id=media_id, storage_key=f"synthetic/{number}", size_bytes=100, uploaded_by="fixture"))
            await session.flush()
            session.add(BundleMedia(catalog_item_id=1, media_id=media_id, position=number - 1))
    await paid_order(store)
    await buyer.tick(sessions, settings, keys)
    rows = await messages(store)
    assert sum(row.method == "sendVideoNote" for row, _ in rows) == 5
    async with sessions() as session:
        grant = await session.scalar(select(BuyerGrant))
    await interact(store, f"buyer:deliver:{grant.id}:1")
    payloads = [payload for row, payload in await messages(store) if row.method == "sendVideoNote"]
    assert len(payloads) == len({payload["media_id"] for payload in payloads}) == 7
