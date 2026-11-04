"""Financial invariants against an isolated PostgreSQL database; provider I/O is mocked."""
import asyncio
import hashlib
import hmac
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from gramly_partners import payments
from gramly_partners.config import Settings
from gramly_partners.content_models import BundleAssignment, ContentCycle, ContentNotification
from gramly_partners.crypto import TokenKeyring
from gramly_partners.crypto_pay import CryptoPay, CryptoPayError, webhook_signature_valid
from gramly_partners.db import build_engine
from gramly_partners.models import (
    Base,
    CatalogItem,
    LedgerEntry,
    ManagedBot,
    Media,
    Outbox,
    Owner,
    PayoutRequest,
    Program,
    ProgramAssignment,
    Sale,
)
from gramly_partners.payment_models import (
    FinanceSettings,
    PaymentDomainEvent,
    PaymentEvent,
    PaymentOrder,
    PaymentReceipt,
)
from gramly_partners.services import balance, request_payout, sale_json, settle_payout


@pytest_asyncio.fixture
async def finance():
    url = os.environ.get("PARTNERS_PAYMENTS_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("Dedicated isolated payments test PostgreSQL required")
    assert url.rsplit("/", 1)[-1] == "gramly_partners_payments_test"
    settings = Settings(database_url=url, interface_bot_token="fake-central-merchant", token_encryption_keys=json.dumps({"1": Fernet.generate_key().decode()}),
        payment_environment="live", stars_enabled=True, crypto_pay_enabled=True,
        crypto_pay_api_base_url="https://pay.crypt.bot",
        crypto_pay_api_token="fake-partners-token-not-a-real-credential", payment_support_username="test_support",
        payment_terms_url="https://example.test/terms")
    keyring = TokenKeyring.parse(settings.token_encryption_keys)
    engine = build_engine(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        session.add_all([Owner(id=1, telegram_id=101), Program(id=1, slug="circles", name="Кружки", is_available=True)])
        await session.flush()
        session.add_all([ManagedBot(id=1, owner_id=1, telegram_id=9001, program_id=1, status="active",
                                   token_ciphertext=keyring.encrypt("fake-bot-token")),
                         Media(id="m1", storage_key="fixture", size_bytes=12, uploaded_by="fixture")])
        await session.flush()
        session.add_all([CatalogItem(id=1, program_id=1, title="Комплект", media_id="m1", state="published",
                                    publication_version=1, price_cents=1000),
                         ProgramAssignment(id=1, bot_id=1, program_id=1),
                         FinanceSettings(id=1, stars_usd_rate=Decimal("0.013"))])
        await session.flush()
        session.add(ContentCycle(id=1, instance_id=1, cycle_key="activation", boundary_at=datetime.now(UTC),
                                 target=15, assigned=1))
        await session.flush()
        session.add(BundleAssignment(instance_id=1, bundle_id=1, cycle_id=1, publication_version=1))
        await session.commit()
    yield settings, keyring, sessions
    await engine.dispose()


async def order_for(finance, provider="telegram_stars", **kwargs):
    settings, _, sessions = finance
    async with sessions() as session:
        row = await payments.create_order(session, bot_id=1, buyer_telegram_id=303, bundle_id=1,
                                          provider=provider, settings=settings, idempotency_key=kwargs.pop("idempotency_key", str(uuid4())), **kwargs)
        await session.commit()
        return row


def stars_update(order, charge="charge1", *, refund=False, buyer=303, amount=None):
    return {"message": {"from": {"id": buyer}, "refunded_payment" if refund else "successful_payment": {
        "invoice_payload": order.id, "currency": "XTR", "total_amount": int(order.expected_amount) if amount is None else amount,
        "telegram_payment_charge_id": charge}}}


async def receive(finance, update, bot_id=None):
    settings, keyring, sessions = finance
    async with sessions() as session:
        assert await payments.process_update(session, settings, keyring, update, bot_id=bot_id)
        await session.commit()


async def test_stars_ceil_snapshot_once_and_unknown_fee_after_detach(finance):
    settings, _, sessions = finance
    order = await order_for(finance)
    assert order.expected_amount == 770
    assert order.rate_snapshot == {"net_usd_per_star": "0.0130000000", "stars": 770}
    async with sessions() as session:
        (await session.get(ManagedBot, 1)).status = "detached"
        (await session.get(FinanceSettings, 1)).stars_usd_rate = Decimal("0.1")
        (await session.get(Program, 1)).owner_share_bps = 2500
        await session.commit()
    await asyncio.gather(receive(finance, stars_update(order)), receive(finance, stars_update(order)))
    async with sessions() as session:
        sales = list(await session.scalars(select(Sale)))
        assert len(sales) == 1 and sales[0].gross_cents == 1001
        assert (sales[0].owner_cents, sales[0].platform_cents, sales[0].fee_cents) == (751, 250, None)
        assert sale_json(sales[0], await session.get(ManagedBot, 1))["gateway_fee_usd"] is None
        assert await session.scalar(select(func.count(PaymentDomainEvent.id))) == 1
        assert (await balance(session, 1, False))["available_usd"] == "7.51"
        assert (await balance(session, 1, False))["stars_equivalent_usd"] == "7.51"
        assert (await balance(session, 1, True))["available_usd"] == "0.00"


async def test_precheckout_bound_buyer_bot_and_unpublished_refused(finance):
    settings, keyring, sessions = finance
    order = await order_for(finance)
    async with sessions() as session:
        for buyer, bot_id, expected in [(303, None, True), (404, None, False), (303, 1, False)]:
            update = {"pre_checkout_query": {"id": str(uuid4()), "from": {"id": buyer}, "invoice_payload": order.id,
                                             "currency": "XTR", "total_amount": 770}}
            await payments.process_update(session, settings, keyring, update, bot_id=bot_id)
            await session.flush()
            outbox = await session.scalar(select(Outbox).order_by(Outbox.id.desc()).limit(1))
            assert json.loads(keyring.decrypt(outbox.payload_ciphertext))["ok"] is expected
        (await session.get(CatalogItem, 1)).state = "archived"
        await session.flush()
        await payments.process_update(session, settings, keyring, update, bot_id=1)
        await session.flush()
        outbox = await session.scalar(select(Outbox).order_by(Outbox.id.desc()).limit(1))
        assert json.loads(keyring.decrypt(outbox.payload_ciphertext))["ok"] is False


async def test_refund_before_payment_and_duplicate_refund_compensate_once(finance):
    _, _, sessions = finance
    order = await order_for(finance)
    await receive(finance, stars_update(order, refund=True))
    await receive(finance, stars_update(order))
    await receive(finance, stars_update(order, refund=True))
    async with sessions() as session:
        assert (await balance(session, 1, False))["available_usd"] == "0.00"
        assert (await session.scalar(select(Sale))).status == "refunded"
        assert await session.scalar(select(func.count(LedgerEntry.id))) == 2


async def test_excess_charge_and_its_refund_do_not_reverse_original_sale(finance):
    _, _, sessions = finance
    order = await order_for(finance)
    await receive(finance, stars_update(order))
    await receive(finance, stars_update(order, "charge2"))
    await receive(finance, stars_update(order, "charge2", refund=True))
    async with sessions() as session:
        assert await session.scalar(select(func.count(Sale.id))) == 1
        assert (await balance(session, 1, False))["available_usd"] == "7.51"
        statuses = list(await session.scalars(select(PaymentReceipt.status)))
        assert sorted(statuses) == ["credited", "excess_refunded", "overpayment"]


async def test_wrong_charge_amount_retained_without_credit(finance):
    _, _, sessions = finance
    order = await order_for(finance)
    await receive(finance, stars_update(order, amount=769))
    async with sessions() as session:
        assert (await session.scalar(select(PaymentReceipt))).status == "unmatched"
        assert await session.scalar(select(func.count(Sale.id))) == 0


@pytest.mark.parametrize("prefixed", [False, True])
async def test_crypto_verified_fee_rate_split_and_repeated_receipt(finance, prefixed):
    _, keyring, sessions = finance
    order = await order_for(finance, "crypto_pay")
    raw = {"invoice_id": 71, "payload": (payments.CRYPTO_PAY_PAYLOAD_PREFIX if prefixed else "") + order.id,
           "status": "paid", "currency_type": "fiat", "fiat": "USD",
           "amount": "10.00", "paid_asset": "TON", "paid_amount": "2", "paid_usd_rate": "5.00",
           "fee_asset": "TON", "fee_amount": "0.06"}
    for _ in range(2):
        async with sessions() as session:
            await payments.verify_crypto(session, keyring, raw, is_test=False)
            await session.commit()
    async with sessions() as session:
        sale = await session.scalar(select(Sale))
        assert (sale.fee_cents, sale.owner_cents, sale.platform_cents) == (30, 728, 242)
        assert sale.rate_snapshot["paid_asset"] == "TON"
        assert await session.scalar(select(func.count(Sale.id))) == 1


async def test_rub_mock_server_only_and_mode_separated(finance):
    settings, keyring, sessions = finance
    test_settings = settings.model_copy(update={"payment_environment": "test"})
    async with sessions() as session:
        order = await payments.create_order(session, bot_id=1, buyer_telegram_id=303, bundle_id=1,
            provider="rub_mock", settings=test_settings, idempotency_key=str(uuid4()), rub_usd_rate=Decimal("100"))
        await session.commit()
        assert order.expected_amount == 1000 and order.original_currency == "RUB"
    async with sessions() as session:
        await payments.confirm_mock_order(session, keyring, order.id)
        await payments.confirm_mock_order(session, keyring, order.id)
        await session.commit()
        assert (await balance(session, 1, True))["available_usd"] == "7.50"
        assert (await balance(session, 1, False))["available_usd"] == "0.00"
        with pytest.raises(HTTPException):
            await request_payout(session, 1, "10.00", False)


async def test_payout_atomic_reserve_minimum_admin_approval_and_unknown_reconcile(finance):
    settings, _, sessions = finance
    async with sessions() as session:
        session.add(LedgerEntry(owner_id=1, kind="commission", amount_cents=3000, is_test=False,
                                valuation_kind="stars_estimate"))
        await session.commit()
    async with sessions() as session:
        with pytest.raises(HTTPException) as exc:
            await request_payout(session, 1, "9.99", False)
        assert exc.value.status_code == 422
        payout = await request_payout(session, 1, "20.00", False)
        await session.commit()
        result = await settle_payout(session, payout["id"], True)
        assert result["status"] == "approved"
        await session.commit()
    calls = []
    class Gateway:
        async def get_transfer(self, spend_id):
            calls.append(("lookup", spend_id))
            return None if len(calls) == 1 else {"spend_id": spend_id, "user_id": "101", "asset": "USDT",
                "amount": "20.000000", "status": "completed", "transfer_id": 999}
        async def rate(self, source): return Decimal("1")
        async def balance(self): return Decimal("100")
        async def transfer(self, user_id, amount, spend_id):
            calls.append(("transfer", spend_id))
            raise CryptoPayError()
    assert await payments._payout_step(sessions, settings, Gateway())
    async with sessions() as session:
        row = await session.get(PayoutRequest, payout["id"])
        assert row.status == "unknown"
        assert (await balance(session, 1, False))["reserved_usd"] == "20.00"
        with pytest.raises(HTTPException):
            await settle_payout(session, row.id, False)
        row.due_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    assert await payments._payout_step(sessions, settings.model_copy(update={"crypto_pay_enabled": False}), Gateway())
    async with sessions() as session:
        row = await session.get(PayoutRequest, payout["id"])
        assert row.status == "paid"
        assert (await balance(session, 1, False))["available_usd"] == "10.00"
        assert (await balance(session, 1, False))["reserved_usd"] == "0.00"
        assert len([call for call in calls if call[0] == "transfer"]) == 1
        assert len({call[1] for call in calls}) == 1


async def test_crypto_hmac_durable_acceptance_and_delayed_retry(finance):
    settings, _, sessions = finance
    app = FastAPI()
    app.state.settings, app.state.sessions = settings, sessions
    app.include_router(payments.router)
    raw = json.dumps({"update_type": "invoice_paid", "request_date": "2000-01-01T00:00:00Z", "payload": {"invoice_id": 9}}).encode()
    signature = hmac.new(hashlib.sha256(settings.crypto_pay_api_token.encode()).digest(), raw, hashlib.sha256).hexdigest()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://partners.test") as client:
        assert (await client.post("/webhooks/payments/crypto", content=raw)).status_code == 403
        for _ in range(2):
            assert (await client.post("/webhooks/payments/crypto", content=raw,
                headers={"Crypto-Pay-API-Signature": signature})).status_code == 200
    async with sessions() as session:
        assert await session.scalar(select(func.count(PaymentEvent.id))) == 1
        assert await session.scalar(select(func.count(Sale.id))) == 0


def test_provider_signature_rejects_non_ascii_and_modified_body():
    assert not webhook_signature_valid("token", b"{}", "я" * 64)
    assert not webhook_signature_valid("token", b"{}", "0" * 64)


async def test_transport_redacts_errors_and_verified_transfer_shape():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500, text="SECRET"))) as client:
        with pytest.raises(CryptoPayError) as exc:
            await CryptoPay(client, "SECRET", "https://provider.test").balance()
        assert "SECRET" not in str(exc.value)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True,
        "result": [{"spend_id": "constant", "transfer_id": 1}]}))) as client:
        assert (await CryptoPay(client, "fake", "https://provider.test").get_transfer("constant"))["transfer_id"] == 1
        with pytest.raises(CryptoPayError):
            await CryptoPay(client, "fake", "https://provider.test").get_transfer("other")


async def test_invoice_and_excess_refund_use_central_merchant_only(finance):
    settings, keyring, sessions = finance
    order = await order_for(finance)
    calls = []
    class CentralTelegram:
        async def call(self, token, method, payload):
            calls.append((token, method))
            assert token == settings.interface_bot_token
            return "https://t.me/$fake-invoice" if method == "createInvoiceLink" else True
    assert await payments._invoice_step(sessions, settings, CentralTelegram(), None, keyring)
    await receive(finance, stars_update(order))
    await receive(finance, stars_update(order, "extra"))
    assert await payments._stars_receipt_step(sessions, settings, CentralTelegram(), keyring)
    assert [method for _, method in calls] == ["createInvoiceLink", "refundStarPayment"]
    async with sessions() as session:
        assert (await balance(session, 1, False))["available_usd"] == "7.51"
        assert await session.scalar(select(func.count(Sale.id))) == 1


@pytest.mark.parametrize("excess", [False, True])
async def test_unknown_stars_refund_alerts_once_after_full_scan_and_reconciles_later(finance, excess):
    settings, keyring, sessions = finance
    order = await order_for(finance)
    await receive(finance, stars_update(order))
    charge = "charge2" if excess else "charge1"
    if excess:
        await receive(finance, stars_update(order, charge))
    async with sessions() as session:
        receipt = await session.scalar(select(PaymentReceipt).order_by(PaymentReceipt.id.desc()).limit(1))
        # The durable unknown state also covers a crash before the refund request was sent.
        receipt.status, receipt.lease_token = "refund_unknown", "crashed-worker"
        receipt.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
        receipt_id = receipt.id
    matched = {"id": charge, "amount": -770, "receiver": {"user": {"id": 303}}}
    transactions = [{"id": f"other-{index}"} for index in range(100)] + [
        {**matched, "id": "wrong-charge"}, {**matched, "receiver": {"user": {"id": 404}}},
        {**matched, "amount": -769}]
    offsets = []
    class CentralTelegram:
        async def call(self, token, method, payload):
            assert token == settings.interface_bot_token and method == "getStarTransactions"
            offsets.append(payload["offset"])
            return {"transactions": transactions[payload["offset"]:payload["offset"] + payload["limit"]]}
    for page in range(4):
        before = datetime.now(UTC)
        assert await payments._stars_receipt_step(sessions, settings, CentralTelegram(), keyring)
        async with sessions() as session:
            current = await session.get(PaymentReceipt, receipt_id)
            assert current.status == "refund_unknown" and current.lease_token is None and current.lease_until is None
            assert current.reconcile_offset == (100 if page % 2 == 0 else 0)
            assert await session.scalar(select(func.count(ContentNotification.id))) == (0 if page == 0 else 1)
            if page % 2:
                assert current.last_error_code == "refund_unconfirmed"
                assert before + timedelta(seconds=1800) <= current.due_at <= datetime.now(UTC) + timedelta(seconds=1800)
                notice = await session.scalar(select(ContentNotification))
                assert notice.kind == "financial_payment_attention"
                assert notice.details["resource_id"] == str(receipt_id) and notice.details["is_test"] is False
            assert (await balance(session, 1, False))["available_usd"] == "7.51"
            current.due_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
    assert offsets == [0, 100, 0, 100]
    transactions[:] = [matched]
    assert await payments._stars_receipt_step(sessions, settings, CentralTelegram(), keyring)
    async with sessions() as session:
        current = await session.get(PaymentReceipt, receipt_id)
        assert current.status == ("excess_refunded" if excess else "refunded")
        assert current.last_error_code is None
        assert (await balance(session, 1, False))["available_usd"] == ("7.51" if excess else "0.00")
        assert await session.scalar(select(func.count(Sale.id))) == 1
        assert await session.scalar(select(func.count(LedgerEntry.id))) == (1 if excess else 2)
    assert not await payments._stars_receipt_step(sessions, settings, CentralTelegram(), keyring)


@pytest.mark.parametrize("history", [None, {}, {"transactions": None}, {"transactions": "invalid"}, {"transactions": [None]}])
async def test_unknown_stars_refund_malformed_history_defers_without_complete_scan_notice(finance, history):
    settings, keyring, sessions = finance
    order = await order_for(finance)
    await receive(finance, stars_update(order))
    async with sessions() as session:
        receipt = await session.scalar(select(PaymentReceipt))
        receipt.status = "refund_unknown"
        await session.commit()
    class CentralTelegram:
        async def call(self, token, method, payload):
            assert method == "getStarTransactions"
            return history
    assert await payments._stars_receipt_step(sessions, settings, CentralTelegram(), keyring)
    async with sessions() as session:
        current = await session.get(PaymentReceipt, receipt.id)
        assert current.status == "refund_unknown" and current.last_error_code == "telegram_transactions_invalid"
        assert current.lease_token is None and current.lease_until is None
        assert await session.scalar(select(func.count(ContentNotification.id))) == 0
        assert (await balance(session, 1, False))["available_usd"] == "7.51"


async def test_false_stars_refund_result_is_deferred_as_unknown(finance):
    settings, keyring, sessions = finance
    order = await order_for(finance)
    await receive(finance, stars_update(order))
    await receive(finance, stars_update(order, "extra"))
    class CentralTelegram:
        async def call(self, token, method, payload):
            assert token == settings.interface_bot_token and method == "refundStarPayment"
            return False
    assert await payments._stars_receipt_step(sessions, settings, CentralTelegram(), keyring)
    async with sessions() as session:
        receipt = await session.scalar(select(PaymentReceipt).order_by(PaymentReceipt.id.desc()).limit(1))
        assert receipt.status == "refund_unknown" and receipt.last_error_code == "refund_unconfirmed"
        assert receipt.lease_token is None and receipt.lease_until is None
        assert (await balance(session, 1, False))["available_usd"] == "7.51"


async def test_client_merchant_receipt_cannot_credit_central_order(finance):
    _, _, sessions = finance
    order = await order_for(finance)
    await receive(finance, stars_update(order), bot_id=1)
    async with sessions() as session:
        assert await session.scalar(select(func.count(Sale.id))) == 0
        assert (await session.scalar(select(PaymentReceipt))).status == "unmatched"


async def test_stars_unknown_invoice_reconciles_central_receipt_after_client_detach(finance):
    settings, keyring, sessions = finance
    order = await order_for(finance)
    calls = []
    class CentralTelegram:
        async def call(self, token, method, payload):
            assert token == settings.interface_bot_token
            calls.append(method)
            if method == "createInvoiceLink":
                raise payments.TelegramError("transport", ambiguous=True)
            return {"transactions": [{"id": "recovered", "amount": 770,
                "source": {"transaction_type": "invoice_payment", "invoice_payload": order.id, "user": {"id": 303}}}]}
    assert await payments._invoice_step(sessions, settings, CentralTelegram(), None, keyring)
    async with sessions() as session:
        row = await session.get(PaymentOrder, order.id)
        assert row.status == "creating"
        row.due_at = datetime.now(UTC) - timedelta(seconds=1)
        bot = await session.get(ManagedBot, 1)
        bot.status, bot.token_ciphertext = "detached", None
        await session.commit()
    assert await payments._invoice_step(sessions, settings, CentralTelegram(), None, keyring)
    async with sessions() as session:
        assert (await session.get(PaymentOrder, order.id)).status == "paid"
        assert (await balance(session, 1, False))["available_usd"] == "7.51"
    assert calls == ["createInvoiceLink", "getStarTransactions"]


async def test_payout_claim_blocks_rejection_during_external_io(finance):
    settings, _, sessions = finance
    async with sessions() as session:
        session.add(LedgerEntry(owner_id=1, kind="commission", amount_cents=2000, is_test=False))
        await session.commit()
        payout = await request_payout(session, 1, "10.00", False)
        await session.commit()
        await settle_payout(session, payout["id"], True)
        await session.commit()
    entered, proceed = asyncio.Event(), asyncio.Event()
    class Gateway:
        async def get_transfer(self, spend_id):
            entered.set()
            await proceed.wait()
            return None
        async def rate(self, source): return Decimal(1)
        async def balance(self): return Decimal(0)
    worker = asyncio.create_task(payments._payout_step(sessions, settings, Gateway()))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        async with sessions() as session:
            with pytest.raises(HTTPException) as exc:
                await settle_payout(session, payout["id"], False)
            assert exc.value.status_code == 409
    finally:
        proceed.set()
        assert await worker
    async with sessions() as session:
        assert (await session.get(PayoutRequest, payout["id"])).status == "approved"
        await settle_payout(session, payout["id"], False)
        await session.commit()
        assert (await balance(session, 1, False))["available_usd"] == "20.00"


async def test_concurrent_payout_requests_cannot_overreserve(finance):
    _, _, sessions = finance
    async with sessions() as session:
        session.add(LedgerEntry(owner_id=1, kind="commission", amount_cents=3000, is_test=False))
        await session.commit()
    async def attempt():
        async with sessions() as session:
            try:
                row = await request_payout(session, 1, "20.00", False)
                await session.commit()
                return row["status"]
            except HTTPException as exc:
                return exc.status_code
    assert sorted(await asyncio.gather(attempt(), attempt()), key=str) == [409, "requested"]
    async with sessions() as session:
        assert (await balance(session, 1, False))["available_usd"] == "10.00"
        assert (await balance(session, 1, False))["reserved_usd"] == "20.00"


@pytest.mark.parametrize("prefixed", [False, True])
async def test_crypto_unknown_creation_reconciles_without_second_invoice(finance, prefixed):
    settings, keyring, sessions = finance
    order = await order_for(finance, "crypto_pay")
    calls = []
    class Gateway:
        async def create_invoice(self, *args):
            calls.append("create")
            assert args[1] == payments.CRYPTO_PAY_PAYLOAD_PREFIX + order.id
            raise CryptoPayError()
        async def invoices(self, **kwargs):
            calls.append("lookup")
            return [{"invoice_id": 899, "payload": "wallet:101:00000000-0000-0000-0000-000000000003", "status": "paid"},
                    {"invoice_id": 900, "payload": (payments.CRYPTO_PAY_PAYLOAD_PREFIX if prefixed else "") + order.id,
                     "status": "active", "bot_invoice_url": "https://t.me/$fake"}]
    assert await payments._invoice_step(sessions, settings, None, Gateway(), keyring)
    async with sessions() as session:
        row = await session.get(PaymentOrder, order.id)
        row.due_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    assert await payments._invoice_step(sessions, settings, None, Gateway(), keyring)
    async with sessions() as session:
        row = await session.get(PaymentOrder, order.id)
        assert row.status == "pending" and row.provider_invoice_id == "900"
    assert calls == ["create", "lookup"]


@pytest.mark.parametrize("prefixed", [False, True])
async def test_shared_crypto_app_polls_and_settles_only_its_own_prefixed_or_legacy_invoice(finance, prefixed):
    settings, keyring, sessions = finance
    order = await order_for(finance, "crypto_pay")
    async with sessions() as session, session.begin():
        row = await session.get(PaymentOrder, order.id)
        row.status = "pending"
        row.provider_invoice_id = "901"
    class Gateway:
        async def invoices(self, **kwargs):
            assert kwargs["invoice_id"] == "901"
            return [{"invoice_id": 900, "payload": "wallet:101:00000000-0000-0000-0000-000000000003", "status": "paid"},
                    {"invoice_id": 901, "payload": (payments.CRYPTO_PAY_PAYLOAD_PREFIX if prefixed else "") + order.id,
                     "status": "paid", "currency_type": "fiat", "fiat": "USD", "amount": "10",
                     "paid_asset": "USDT", "paid_amount": "10", "paid_usd_rate": "1",
                     "fee_asset": "USDT", "fee_amount": "0.30"}]
    assert await payments._invoice_step(sessions, settings, None, Gateway(), keyring)
    async with sessions() as session:
        sale = await session.scalar(select(Sale))
        assert sale.order_id == order.id and sale.provider_reference == "crypto_pay:live:901"
        assert (await session.get(PaymentOrder, order.id)).status == "paid"
        assert await session.scalar(select(func.count()).select_from(Sale)) == 1


@pytest.mark.parametrize("payload", ["wallet:101:00000000-0000-0000-0000-000000000003", "00000000-0000-0000-0000-000000000099",
                                    "gramlypartners:00000000-0000-0000-0000-000000000099", {"foreign": "payload"}])
async def test_shared_crypto_app_foreign_invoice_never_credits_partners(finance, payload):
    _, keyring, sessions = finance
    await order_for(finance, "crypto_pay")
    raw = {"invoice_id": 999, "payload": payload, "status": "paid", "currency_type": "fiat", "fiat": "USD",
           "amount": "10", "paid_asset": "USDT", "paid_amount": "10", "paid_usd_rate": "1",
           "fee_asset": "USDT", "fee_amount": "0.30"}
    async with sessions() as session, session.begin():
        await payments.verify_crypto(session, keyring, raw, is_test=False)
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Sale)) == 0
        assert await session.scalar(select(func.count()).select_from(LedgerEntry)) == 0
        assert (await session.scalar(select(PaymentReceipt))).status == "unmatched"


def test_crypto_checkout_requires_support_but_does_not_require_stars_terms():
    settings = Settings(payment_environment="live", crypto_pay_enabled=True, stars_enabled=True,
        interface_bot_token="fake-central", crypto_pay_api_token="fake-crypto",
        crypto_pay_api_base_url="https://pay.crypt.bot", payment_support_username="gramlymanager")
    assert settings.payment_terms_url == ""
    assert payments.enabled(settings, "crypto_pay")
    assert not payments.enabled(settings, "telegram_stars")
    assert not payments.enabled(settings.model_copy(update={"payment_support_username": ""}), "crypto_pay")


async def test_environment_gates_fail_closed_even_with_unvalidated_model_copy(finance):
    settings, _, _ = finance
    assert payments.enabled(settings, "telegram_stars")
    assert payments.enabled(settings, "crypto_pay")
    assert not payments.enabled(settings.model_copy(update={"crypto_pay_api_base_url": "https://testnet-pay.crypt.bot"}), "crypto_pay")
    assert not payments.enabled(settings.model_copy(update={"crypto_pay_api_base_url": "https://pay.crypt.bot@evil.test"}), "crypto_pay")
    assert not payments.enabled(settings.model_copy(update={"payment_environment": "test"}), "telegram_stars")
    assert not payments.enabled(settings.model_copy(update={"payment_terms_url": ""}), "telegram_stars")


async def test_rate_revision_conflict_preserves_accounting_snapshot(finance):
    settings, _, sessions = finance
    order = await order_for(finance)
    async with sessions() as session:
        await payments.set_finance_settings(session, "0.02", 1)
        await session.commit()
        with pytest.raises(HTTPException) as exc:
            await payments.set_finance_settings(session, "0.03", 1)
        assert exc.value.status_code == 409
        assert (await payments.finance_settings_json(session, settings))["stars_usd_rate"] == "0.0200000000"
    await receive(finance, stars_update(order))
    async with sessions() as session:
        assert (await session.scalar(select(Sale))).rate_snapshot["net_usd_per_star"] == "0.0130000000"


async def test_testnet_invoice_id_does_not_hide_live_invoice_with_same_number(finance):
    settings, keyring, sessions = finance
    test_settings = settings.model_copy(update={"payment_environment": "test", "crypto_pay_api_base_url": "https://testnet-pay.crypt.bot"})
    async with sessions() as session:
        test_order = await payments.create_order(session, bot_id=1, buyer_telegram_id=303, bundle_id=1,
            provider="crypto_pay", settings=test_settings, idempotency_key=str(uuid4()))
        await session.commit()
    live_order = await order_for(finance, "crypto_pay")
    for order, is_test in [(test_order, True), (live_order, False)]:
        raw = {"invoice_id": 77, "payload": order.id, "status": "paid", "currency_type": "fiat", "fiat": "USD",
               "amount": "10", "paid_asset": "USDT", "paid_amount": "10", "paid_usd_rate": "1",
               "fee_asset": "USDT", "fee_amount": "0.30"}
        async with sessions() as session:
            await payments.verify_crypto(session, keyring, raw, is_test=is_test)
            await session.commit()
    async with sessions() as session:
        assert await session.scalar(select(func.count(Sale.id))) == 2
        assert (await balance(session, 1, True))["available_usd"] == "7.28"
        assert (await balance(session, 1, False))["available_usd"] == "7.28"


async def test_conversion_does_not_cross_assignment_and_counts_people_once(finance):
    from gramly_partners.models import StartEvent
    from gramly_partners.services import totals
    _, _, sessions = finance
    at = datetime.now(UTC)
    async with sessions() as session:
        (await session.get(ProgramAssignment, 1)).ended_at = at
        await session.flush()
        session.add(ProgramAssignment(id=2, bot_id=1, program_id=1))
        await session.flush()
        session.add(StartEvent(bot_id=1, telegram_user_id=303, update_id="old", instance_id=1,
                               occurred_at=at, is_test=False))
        session.add(Sale(provider_reference="conversion-test", owner_id=1, bot_id=1, program_id=1,
            instance_id=2, program_name="Кружки", owner_share_bps=7500, buyer_telegram_id=303,
            gross_cents=100, fee_cents=0, owner_cents=75, platform_cents=25, is_test=False, created_at=at))
        await session.flush()
        first = await totals(session, [1], at - timedelta(days=1), at + timedelta(days=1), False)
        assert first["started_users"] == 1 and first["buyers"] == 0
        session.add(StartEvent(bot_id=1, telegram_user_id=303, update_id="new", instance_id=2,
                               occurred_at=at, is_test=False))
        await session.flush()
        second = await totals(session, [1], at - timedelta(days=1), at + timedelta(days=1), False)
        assert second["started_users"] == 1 and second["buyers"] == 1
        assert second["conversion_percent"] == "100.00"


async def test_unknown_fee_crypto_event_is_retained_until_verified(finance):
    settings, keyring, sessions = finance
    order = await order_for(finance, "crypto_pay")
    raw = {"invoice_id": 99, "payload": order.id, "status": "paid", "currency_type": "fiat", "fiat": "USD",
           "amount": "10", "paid_asset": "USDT", "paid_amount": "10", "paid_usd_rate": "1"}
    async with sessions() as session:
        session.add(PaymentEvent(provider="crypto_pay", event_key="event", provider_reference="99",
                                 payload_ciphertext=keyring.encrypt("verified-webhook"), is_test=False))
        await session.commit()
    class Gateway:
        async def invoices(self, **kwargs): return [raw]
    assert await payments._crypto_event_step(sessions, settings, Gateway(), keyring)
    async with sessions() as session:
        event = await session.scalar(select(PaymentEvent))
        assert event.status == "pending" and event.payload_ciphertext
        assert await session.scalar(select(func.count(Sale.id))) == 0
        event.due_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    raw.update(fee_asset="USDT", fee_amount="0.30")
    assert await payments._crypto_event_step(sessions, settings, Gateway(), keyring)
    async with sessions() as session:
        event = await session.scalar(select(PaymentEvent))
        assert event.status == "done" and not event.payload_ciphertext
        assert await session.scalar(select(func.count(Sale.id))) == 1


async def test_order_nonce_is_durable_and_changed_intent_conflicts(finance):
    _, _, sessions = finance
    nonce = str(uuid4())
    first, second = await asyncio.gather(order_for(finance, idempotency_key=nonce), order_for(finance, idempotency_key=nonce))
    assert first.id == second.id
    async with sessions() as session:
        (await session.get(CatalogItem, 1)).price_cents = 9999
        await session.commit()
    repeated = await order_for(finance, idempotency_key=nonce)
    assert repeated.id == first.id and repeated.price_cents == 1000
    with pytest.raises(HTTPException) as exc:
        await order_for(finance, "crypto_pay", idempotency_key=nonce)
    assert exc.value.status_code == 409
    async with sessions() as session:
        assert await session.scalar(select(func.count(PaymentOrder.id))) == 1


async def test_unknown_stars_link_can_be_reissued_for_same_order_without_charge(finance):
    settings, keyring, sessions = finance
    order = await order_for(finance)
    calls = []
    class CentralTelegram:
        async def call(self, token, method, payload):
            assert token == settings.interface_bot_token
            calls.append((method, payload.get("payload")))
            if method == "createInvoiceLink":
                if len(calls) == 1:
                    raise payments.TelegramError("transport", ambiguous=True)
                return "https://t.me/$replacement"
            return {"transactions": []}
    for _ in range(3):
        assert await payments._invoice_step(sessions, settings, CentralTelegram(), None, keyring)
        async with sessions() as session:
            row = await session.get(PaymentOrder, order.id)
            row.due_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
    assert calls == [("createInvoiceLink", order.id), ("getStarTransactions", None), ("createInvoiceLink", order.id)]
    async with sessions() as session:
        row = await session.get(PaymentOrder, order.id)
        assert row.status == "pending" and row.invoice_url == "https://t.me/$replacement"
        assert await session.scalar(select(func.count(Sale.id))) == 0
        assert await session.scalar(select(func.count(LedgerEntry.id))) == 0
        assert await session.scalar(select(func.count(Outbox.id))) == 1


async def test_disabled_new_checkout_still_settles_existing_paid_invoice(finance):
    settings, keyring, sessions = finance
    order = await order_for(finance, "crypto_pay")
    async with sessions() as session:
        row = await session.get(PaymentOrder, order.id)
        row.status, row.provider_invoice_id = "pending", "17"
        await session.commit()
    disabled = settings.model_copy(update={"crypto_pay_enabled": False, "payment_terms_url": ""})
    class Gateway:
        async def invoices(self, **kwargs):
            return [{"invoice_id": 17, "payload": order.id, "status": "paid", "currency_type": "fiat", "fiat": "USD",
                "amount": "10", "paid_asset": "USDT", "paid_amount": "10", "paid_usd_rate": "1",
                "fee_asset": "USDT", "fee_amount": "0.30"}]
    assert await payments._invoice_step(sessions, disabled, None, Gateway(), keyring)
    async with sessions() as session:
        assert (await session.get(PaymentOrder, order.id)).status == "paid"
        assert (await balance(session, 1, False))["available_usd"] == "7.28"
        with pytest.raises(HTTPException):
            await payments.create_order(session, bot_id=1, buyer_telegram_id=303, bundle_id=1,
                provider="crypto_pay", settings=disabled, idempotency_key=str(uuid4()))


async def test_capped_retry_and_one_attention_notification_after_eight_failures(finance):
    _, _, sessions = finance
    order = await order_for(finance, "crypto_pay")
    async with sessions() as session:
        row = await session.get(PaymentOrder, order.id)
        row.attempts, row.lease_token = 8, "claim-eight"
        await session.commit()
    before = datetime.now(UTC)
    await payments._defer(sessions, PaymentOrder, row, "provider_unavailable")
    async with sessions() as session:
        current = await session.get(PaymentOrder, order.id)
        assert 900 < (current.due_at - before).total_seconds() <= 1801
        current.attempts, current.lease_token = 9, "claim-nine"
        await session.commit()
    await payments._defer(sessions, PaymentOrder, current, "provider_unavailable")
    async with sessions() as session:
        assert await session.scalar(select(func.count(ContentNotification.id))) == 1
        assert (await session.get(PaymentOrder, order.id)).status == "queued"


async def test_verified_payment_time_survives_delayed_webhook_month_boundary(finance):
    _, keyring, sessions = finance
    order = await order_for(finance)
    paid_at = datetime(2026, 10, 31, 20, 59, tzinfo=UTC)  # 23:59 Moscow, previous month.
    update = stars_update(order)
    update["message"]["date"] = int(paid_at.timestamp())
    await receive(finance, update)
    crypto_order = await order_for(finance, "crypto_pay")
    async with sessions() as session:
        await payments.verify_crypto(session, keyring, {"invoice_id": 81, "payload": crypto_order.id,
            "status": "paid", "currency_type": "fiat", "fiat": "USD", "amount": "10", "paid_asset": "USDT",
            "paid_amount": "10", "paid_usd_rate": "1", "fee_asset": "USDT", "fee_amount": "0.30",
            "paid_at": "2026-10-31T20:59:00Z"}, is_test=False)
        await session.commit()
        assert set(await session.scalars(select(Sale.created_at))) == {paid_at}


@pytest.mark.parametrize("order_is_test", [False, True])
async def test_stars_receipt_realm_cannot_be_selected_by_order_payload(finance, order_is_test):
    settings, keyring, sessions = finance
    correct = settings.model_copy(update={"payment_environment": "test" if order_is_test else "live",
                                          "telegram_test_environment": order_is_test})
    wrong = settings.model_copy(update={"payment_environment": "live" if order_is_test else "test",
                                        "telegram_test_environment": not order_is_test})
    async with sessions() as session:
        order = await payments.create_order(session, bot_id=1, buyer_telegram_id=303, bundle_id=1,
            provider="telegram_stars", settings=correct, idempotency_key=str(uuid4()))
        await session.commit()
    async with sessions() as session:
        await payments.process_update(session, wrong, keyring, stars_update(order))
        await session.commit()
        receipt = await session.scalar(select(PaymentReceipt))
        assert receipt.status == "unmatched" and receipt.is_test is not order_is_test
        assert await session.scalar(select(func.count(Sale.id))) == 0
        assert await session.scalar(select(func.count(LedgerEntry.id))) == 0
    # A mismatched-realm event must not poison the same charge in its authentic environment.
    async with sessions() as session:
        await payments.process_update(session, correct, keyring, stars_update(order))
        await session.commit()
        assert await session.scalar(select(func.count(Sale.id))) == 1
        assert (await balance(session, 1, order_is_test))["available_usd"] == "7.51"
        assert (await balance(session, 1, not order_is_test))["available_usd"] == "0.00"


@pytest.mark.parametrize("order_is_test", [False, True])
async def test_stars_refund_from_other_realm_cannot_reverse_sale(finance, order_is_test):
    settings, keyring, sessions = finance
    correct = settings.model_copy(update={"payment_environment": "test" if order_is_test else "live",
                                          "telegram_test_environment": order_is_test})
    wrong = settings.model_copy(update={"payment_environment": "live" if order_is_test else "test",
                                        "telegram_test_environment": not order_is_test})
    async with sessions() as session:
        order = await payments.create_order(session, bot_id=1, buyer_telegram_id=303, bundle_id=1,
            provider="telegram_stars", settings=correct, idempotency_key=str(uuid4()))
        await payments.process_update(session, correct, keyring, stars_update(order))
        await session.commit()
    async with sessions() as session:
        await payments.process_update(session, wrong, keyring, stars_update(order, refund=True))
        await session.commit()
        receipt = await session.scalar(select(PaymentReceipt).where(PaymentReceipt.kind == "refund"))
        assert receipt.status == "unmatched" and receipt.is_test is not order_is_test
        assert (await session.scalar(select(Sale))).status == "confirmed"
        assert (await balance(session, 1, order_is_test))["available_usd"] == "7.51"
        assert (await balance(session, 1, not order_is_test))["available_usd"] == "0.00"
    async with sessions() as session:
        await payments.process_update(session, correct, keyring, stars_update(order, refund=True))
        await session.commit()
        assert (await session.scalar(select(Sale))).status == "refunded"
        assert (await balance(session, 1, order_is_test))["available_usd"] == "0.00"


async def test_expired_stars_invoice_finishes_all_pages_then_stops_polling_and_accepts_late_payment(finance):
    settings, keyring, sessions = finance
    order = await order_for(finance)
    async with sessions() as session:
        row = await session.get(PaymentOrder, order.id)
        row.status, row.invoice_url = "pending", "https://t.me/$expired"
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    transactions = [{"id": str(index), "amount": 1, "source": {"transaction_type": "invoice_payment",
        "invoice_payload": "another-order", "user": {"id": 404}}} for index in range(201)]
    offsets = []
    class CentralTelegram:
        async def call(self, token, method, payload):
            assert token == settings.interface_bot_token and method == "getStarTransactions"
            offsets.append(payload["offset"])
            return {"transactions": transactions[payload["offset"]:payload["offset"] + payload["limit"]]}
    for page, expected_status in enumerate(["pending", "pending", "expired"]):
        assert await payments._invoice_step(sessions, settings, CentralTelegram(), None, keyring)
        async with sessions() as session:
            row = await session.get(PaymentOrder, order.id)
            assert row.status == expected_status
            if page < 2:
                assert row.reconcile_offset == (page + 1) * 100
            row.due_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
    assert offsets == [0, 100, 200]
    assert not await payments._invoice_step(sessions, settings, CentralTelegram(), None, keyring)
    assert offsets == [0, 100, 200]
    await receive(finance, stars_update(order, "late-charge"))
    async with sessions() as session:
        assert (await session.get(PaymentOrder, order.id)).status == "paid"
        assert (await balance(session, 1, False))["available_usd"] == "7.51"


async def test_explicit_ingress_realm_survives_worker_environment_change(finance):
    settings, keyring, sessions = finance
    admitted_test = settings.model_copy(update={"payment_environment": "test", "telegram_test_environment": True})
    async with sessions() as session:
        order = await payments.create_order(session, bot_id=1, buyer_telegram_id=303, bundle_id=1,
            provider="telegram_stars", settings=admitted_test, idempotency_key=str(uuid4()))
        await session.commit()
    async with sessions() as session:
        # Receipt was authenticated in test before a configuration change; live worker must keep test mode.
        await payments.process_update(session, settings, keyring, stars_update(order), ingress_is_test=True)
        await session.commit()
        receipt = await session.scalar(select(PaymentReceipt))
        assert receipt.is_test is True and receipt.status == "credited"
        assert (await balance(session, 1, True))["available_usd"] == "7.51"
        assert (await balance(session, 1, False))["available_usd"] == "0.00"


@pytest.mark.parametrize("terminal", ["paid", "refunded"])
async def test_inflight_crypto_poll_cannot_reset_concurrent_terminal_settlement(finance, terminal):
    settings, keyring, sessions = finance
    order = await order_for(finance, "crypto_pay")
    raw = {"invoice_id": 171, "payload": order.id, "status": "paid", "currency_type": "fiat", "fiat": "USD",
           "amount": "10", "paid_asset": "USDT", "paid_amount": "10", "paid_usd_rate": "1",
           "fee_asset": "USDT", "fee_amount": "0.30", "bot_invoice_url": "https://t.me/$same-order"}
    async with sessions() as session:
        row = await session.get(PaymentOrder, order.id)
        row.status, row.provider_invoice_id = "pending", "171"
        await session.commit()
    class Gateway:
        async def invoices(self, **kwargs):
            # Simulate an authenticated webhook worker committing while the polling worker waits on HTTP.
            async with sessions() as session:
                await payments.verify_crypto(session, keyring, raw, is_test=False)
                if terminal == "refunded":
                    current = await session.get(PaymentOrder, order.id)
                    receipt = await session.scalar(select(PaymentReceipt).where(PaymentReceipt.order_id == order.id))
                    await payments._refund(session, current, receipt)
                await session.commit()
            return [raw]
    assert await payments._invoice_step(sessions, settings, None, Gateway(), keyring)
    async with sessions() as session:
        current = await session.get(PaymentOrder, order.id)
        assert current.status == terminal and current.lease_token is None and current.lease_until is None
        assert (await session.scalar(select(Sale))).status == ("confirmed" if terminal == "paid" else "refunded")
        assert await session.scalar(select(func.count(Sale.id))) == 1
        assert (await balance(session, 1, False))["available_usd"] == ("7.28" if terminal == "paid" else "0.00")
    assert not await payments._invoice_step(sessions, settings, None, Gateway(), keyring)
