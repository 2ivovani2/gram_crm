from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import billing, commercial, finance, wallet
from gramly_welcome.crypto_pay import CryptoInvoice, CryptoPayError, parse_invoice
from gramly_welcome.db import ApplicationSession
from gramly_welcome.models import (
    Owner,
    Plan,
    WalletAccount,
    WalletConsent,
    WalletEntry,
    WalletOperation,
    WalletRenewal,
)

PG = pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")


@pytest.mark.parametrize("raw", ["2.99", "0", "-3", "3.001", "1e3", "nan", "inf", "3 USDT", "", "+3"])
def test_top_up_rejects_invalid_input(raw: str) -> None:
    with pytest.raises(finance.FinanceError):
        wallet.money(raw, top_up=True)


@pytest.mark.parametrize("raw,expected", [("3", "3.00"), ("3,50", "3.50"), ("1000000.01", "1000000.01")])
def test_exact_amount(raw: str, expected: str) -> None:
    assert str(wallet.money(raw, top_up=True)) == expected


@asynccontextmanager
async def fixture(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[async_sessionmaker[ApplicationSession], int, AsyncMock]]:
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"])
    sessions = async_sessionmaker(engine, class_=ApplicationSession, expire_on_commit=False)
    async with sessions() as session:
        owner = Owner(telegram_id=-(uuid.uuid4().int % 1_000_000_000_000))
        session.add(owner)
        await session.flush()
        plan = await session.scalar(select(Plan).where(Plan.slug == "business"))
        assert plan is not None
        # Keep configuration untouched; the quote receives the existing product contract.
        plan.price_rub = Decimal("900")
        plan.crypto_pay_enabled = True
        await session.commit()
        owner_id = owner.id
    monkeypatch.setattr(commercial, "feature_flag_enabled", AsyncMock(return_value=True))
    client = AsyncMock()
    client.exchange_rate.return_value = Decimal("90")
    try:
        yield sessions, owner_id, client
    finally:
        # Immutable journal fixtures remain only in the disposable local test database.
        await engine.dispose()


def paid(op: WalletOperation, **overrides: object) -> CryptoInvoice:
    raw: dict[str, object] = {"invoice_id": op.invoice_id or str(uuid.uuid4()), "status": "paid", "amount": str(op.amount),
        "currency_type": "crypto", "asset": "USDT", "paid_asset": "USDT", "payload": f"wallet:{op.owner_id}:{op.id}"}
    raw.update(overrides)
    return parse_invoice(raw)


@PG
@pytest.mark.asyncio
async def test_top_up_saved_before_provider_and_exactly_once(monkeypatch: pytest.MonkeyPatch) -> None:
    async with fixture(monkeypatch) as (sessions, owner_id, client):
        async def create(**kwargs: object) -> CryptoInvoice:
            async with sessions() as check:
                op = await check.scalar(select(WalletOperation).where(WalletOperation.owner_id == owner_id))
                assert op is not None and op.status == "pending"
                account = await check.get(WalletAccount, owner_id)
                assert account is not None
                assert account.balance == 0
            return parse_invoice({"invoice_id": str(uuid.uuid4()), "amount": str(kwargs["amount"]), "status": "active",
                "currency_type": "crypto", "asset": "USDT", "payload": kwargs["payload"], "bot_invoice_url": "https://t.me/CryptoBot?start=test"})
        client.create_usdt_invoice.side_effect = create
        async with sessions() as session:
            op = await wallet.create_top_up(session, owner_id, "5", "topup-one", client)
            assert (await wallet.create_top_up(session, owner_id, "5", "topup-one", client)).id == op.id
        invoice = paid(op)
        async def settle() -> None:
            async with sessions() as session:
                await billing.verify_and_settle_crypto_invoice(session, client, invoice.invoice_id, invoice=invoice)
        await asyncio.gather(settle(), settle())
        async with sessions() as session:
            account = await session.get(WalletAccount, owner_id)
            assert account is not None
            assert account.balance == Decimal("5.00")
            assert await session.scalar(select(func.count(WalletEntry.id)).where(WalletEntry.owner_id == owner_id)) == 1
        assert client.create_usdt_invoice.await_count == 1


@PG
@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"amount": "6"}, {"asset": "TON"}, {"currency_type": "fiat", "fiat": "USD"}, {"status": "active"}, {"payload": "wallet:999999999:00000000-0000-0000-0000-000000000000"}])
async def test_tampered_invoice_never_credits(monkeypatch: pytest.MonkeyPatch, changes: dict[str, str]) -> None:
    async with fixture(monkeypatch) as (sessions, owner_id, client):
        async with sessions() as session:
            await wallet.account(session, owner_id)
            op = WalletOperation(owner_id=owner_id, idempotency_key="tamper", amount=Decimal(5), kind="top_up", invoice_id=str(uuid.uuid4()))
            session.add(op)
            await session.commit()
            with pytest.raises(finance.FinanceError):
                await wallet.settle_top_up(session, paid(op, **changes))
            await session.rollback()
            account = await session.get(WalletAccount, owner_id)
            assert account is not None
            assert account.balance == 0


@PG
@pytest.mark.asyncio
async def test_parallel_purchases_cannot_overdraw_and_replay_does_not_grant_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    async with fixture(monkeypatch) as (sessions, owner_id, client):
        async with sessions() as session:
            await wallet.adjust(session, owner_id, Decimal(15), "fund", "admin", "test credit")
            first = await wallet.quote(session, owner_id, 1, "business", "buy1", client)
            second = await wallet.quote(session, owner_id, 1, "business", "buy2", client)
        async def pay(op_id: uuid.UUID) -> WalletOperation:
            async with sessions() as session:
                return await wallet.pay(session, owner_id, op_id)
        a, b = await asyncio.gather(pay(first.id), pay(second.id))
        assert sorted([a.status, b.status]) == ["failed", "succeeded"]
        successful = a if a.status == "succeeded" else b
        assert successful.activation == "active", successful.error
        async with sessions() as session:
            from gramly_welcome.models import Subscription
            subscription = await session.scalar(select(Subscription).where(Subscription.owner_id == owner_id))
            assert subscription is not None
            before = subscription.ends_at
            await wallet.pay(session, owner_id, successful.id)
            subscription = await session.scalar(select(Subscription).where(Subscription.owner_id == owner_id))
            assert subscription is not None
            after = subscription.ends_at
            assert after == before
            account = await session.get(WalletAccount, owner_id)
            assert account is not None
            assert account.balance == Decimal(5)
            total = await session.scalar(select(func.sum(WalletEntry.amount)).where(WalletEntry.owner_id == owner_id))
            assert total == Decimal(5)
            row = await session.get(WalletRenewal, (owner_id, "business"))
            assert row is not None
            assert row.enabled and row.deadline - row.period_end == timedelta(hours=72)
            assert await session.scalar(select(func.count(WalletConsent.id)).where(WalletConsent.owner_id == owner_id)) == 1


@PG
@pytest.mark.asyncio
async def test_activation_failure_keeps_debit_and_durable_review(monkeypatch: pytest.MonkeyPatch) -> None:
    async with fixture(monkeypatch) as (sessions, owner_id, client):
        settlement = AsyncMock(side_effect=RuntimeError("private provider secret"))
        monkeypatch.setattr(wallet, "settle_payment", settlement)
        async with sessions() as session:
            await wallet.adjust(session, owner_id, Decimal(20), "fund", "admin", "test credit")
            op = await wallet.quote(session, owner_id, 1, "business", "buy", client)
            op = await wallet.pay(session, owner_id, op.id)
            assert op.activation == "review" and op.status == "succeeded"
            assert op.error == "activation:RuntimeError"
            account = await session.get(WalletAccount, owner_id)
            assert account is not None
            assert account.balance == Decimal(10)
            await wallet.pay(session, owner_id, op.id)
            account = await session.get(WalletAccount, owner_id)
            assert account is not None
            assert account.balance == Decimal(10)
            from gramly_welcome.models import OwnerNotification
            notices = list((await session.scalars(select(OwnerNotification).where(OwnerNotification.owner_id == owner_id))).all())
            assert any("проверку" in row.payload["body"] for row in notices)
        assert settlement.await_count == 1


@PG
@pytest.mark.asyncio
async def test_admin_audit_compensation_and_immutable_journal(monkeypatch: pytest.MonkeyPatch) -> None:
    async with fixture(monkeypatch) as (sessions, owner_id, client):
        async with sessions() as session:
            original = await wallet.adjust(session, owner_id, Decimal("3.25"), "fund", "admin", "Reason")
            assert (await wallet.adjust(session, owner_id, Decimal("3.25"), "fund", "admin", "Reason")).id == original.id
            original_id = original.id
            with pytest.raises(finance.FinanceError):
                await wallet.adjust(session, owner_id, Decimal(-4), "bad", "admin", "Reason")
            await session.rollback()
            await wallet.adjust(session, owner_id, Decimal("-3.25"), "reverse", "admin", "Correction", kind="reversal", original_id=original_id)
            account = await session.get(WalletAccount, owner_id)
            assert account is not None
            assert account.balance == 0
            with pytest.raises(finance.FinanceError):
                await wallet.adjust(session, owner_id, Decimal("-3.25"), "reverse2", "admin", "Again", kind="reversal", original_id=original_id)
            await session.rollback()
            with pytest.raises(DBAPIError):
                await session.execute(text("UPDATE wallet_entry SET reason = 'changed' WHERE owner_id=:owner"), {"owner": owner_id})
            await session.rollback()
            assert len(await wallet.history(session, owner_id, "all")) == 2


@PG
@pytest.mark.asyncio
async def test_expiration_keeps_all_history_and_timeout_is_not_reissued(monkeypatch: pytest.MonkeyPatch) -> None:
    async with fixture(monkeypatch) as (sessions, owner_id, client):
        client.create_usdt_invoice.side_effect = CryptoPayError("timeout")
        async with sessions() as session:
            op = await wallet.create_top_up(session, owner_id, "5", "timeout", client)
            assert op.error == "invoice_creation_unconfirmed" and op.status == "pending"
            await wallet.create_top_up(session, owner_id, "5", "timeout", client)
            assert client.create_usdt_invoice.await_count == 1
            # An authenticated payment can recover creation whose response was lost.
            await wallet.settle_top_up(session, paid(op))
            other = WalletOperation(owner_id=owner_id, idempotency_key="expired", amount=Decimal(3), kind="top_up", invoice_id=str(uuid.uuid4()))
            session.add(other)
            await session.commit()
            client.get_invoice.return_value = parse_invoice({"invoice_id": other.invoice_id, "amount": "3", "status": "expired", "currency_type": "crypto", "asset": "USDT", "payload": f"wallet:{owner_id}:{other.id}"})
            own_invoice = client.get_invoice.return_value
            client.get_invoice.side_effect = lambda invoice_id: own_invoice if invoice_id == other.invoice_id else parse_invoice({"invoice_id": invoice_id, "amount": "3", "status": "active", "currency_type": "crypto", "asset": "USDT"})
            for _ in range(100):
                await wallet.reconcile_top_up(session, client)
                await session.refresh(other)
                if other.status == "failed":
                    break
            items = await wallet.history(session, owner_id, "topups")
            assert {row.status for row in items} == {"failed", "succeeded"}


@PG
@pytest.mark.asyncio
async def test_renewal_disable_enable_hourly_retry_and_hard_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    async with fixture(monkeypatch) as (sessions, owner_id, client):
        from gramly_welcome.models import Subscription
        async with sessions() as session:
            await wallet.adjust(session, owner_id, Decimal(10), "fund", "admin", "test credit")
            op = await wallet.quote(session, owner_id, 1, "business", "buy", client)
            assert (await wallet.pay(session, owner_id, op.id)).activation == "active"
            now = datetime.now(UTC)
            row = await session.get(WalletRenewal, (owner_id, "business"))
            assert row is not None
            row.period_end, row.deadline, row.next_attempt = now - timedelta(minutes=1), now + timedelta(hours=72) - timedelta(minutes=1), now - timedelta(minutes=1)
            subscription = await session.scalar(select(Subscription).where(Subscription.owner_id == owner_id))
            assert subscription is not None
            subscription.ends_at = row.period_end
            subscription.starts_at = row.period_end - timedelta(days=30)
            await session.commit()
            paid_end = subscription.ends_at
            original_deadline = row.deadline
            await wallet.toggle_renewal(session, owner_id, "business", False, "off1")
            assert row.next_attempt is None and subscription.ends_at == paid_end
            assert not await wallet.process_renewal(session, client)
            await wallet.toggle_renewal(session, owner_id, "business", True, "on1")
            assert row.deadline == original_deadline
            assert await wallet.process_renewal(session, client)
            await session.refresh(row)
            assert row.next_attempt is not None
            assert row.attempts == 1 and row.next_attempt > now + timedelta(minutes=59)
            account = await session.get(WalletAccount, owner_id)
            assert account is not None
            assert account.balance == 0
            count = await session.scalar(select(func.count(WalletOperation.id)).where(WalletOperation.owner_id == owner_id))
            assert not await wallet.process_renewal(session, client)
            row.deadline = datetime.now(UTC) - timedelta(seconds=1)
            row.period_end = row.deadline - timedelta(hours=72)
            row.next_attempt = row.deadline
            subscription.ends_at, subscription.starts_at = row.period_end, row.period_end - timedelta(days=30)
            await session.commit()
            assert await wallet.process_renewal(session, client)
            assert row.next_attempt is None and row.last_state == "window_ended"
            assert await session.scalar(select(func.count(WalletOperation.id)).where(WalletOperation.owner_id == owner_id)) == count
            await wallet.toggle_renewal(session, owner_id, "business", False, "off2")
            await wallet.toggle_renewal(session, owner_id, "business", True, "on2")
            assert row.next_attempt is None


@PG
@pytest.mark.asyncio
async def test_successful_renewal_and_cancel_after_quote(monkeypatch: pytest.MonkeyPatch) -> None:
    async with fixture(monkeypatch) as (sessions, owner_id, client):
        async with sessions() as session:
            await wallet.adjust(session, owner_id, Decimal(30), "fund", "admin", "test credit")
            op = await wallet.quote(session, owner_id, 1, "business", "buy", client)
            await wallet.pay(session, owner_id, op.id)
            row = await session.get(WalletRenewal, (owner_id, "business"))
            assert row is not None
            row.period_end = datetime.now(UTC) - timedelta(seconds=1)
            row.deadline, row.next_attempt = row.period_end + timedelta(hours=72), row.period_end
            from gramly_welcome.models import Subscription
            current = await session.scalar(select(Subscription).where(Subscription.owner_id == owner_id))
            assert current is not None
            current.ends_at, current.starts_at = row.period_end, row.period_end - timedelta(days=30)
            await session.commit()
            assert await wallet.process_renewal(session, client)
            await session.refresh(row)
            assert row.period_end > datetime.now(UTC) and row.attempts == 0
            account = await session.get(WalletAccount, owner_id)
            assert account is not None
            assert account.balance == Decimal(10)
            staged = await wallet.quote(session, owner_id, 1, "business", "staged", client)
            staged.snapshot = {**staged.snapshot, "renewal": True, "period_end": row.period_end.isoformat()}
            await session.commit()
            await wallet.toggle_renewal(session, owner_id, "business", False, "cancel-before-debit")
            assert (await wallet.pay(session, owner_id, staged.id)).error == "renewal_canceled"
            account = await session.get(WalletAccount, owner_id)
            assert account is not None
            assert account.balance == Decimal(10)


@PG
@pytest.mark.asyncio
async def test_private_wallet_uses_existing_manager_and_shared_renewal_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    from gramly_welcome.models import PrivateSubscription
    from gramly_welcome.private_subscriptions import set_private_renewal
    async with fixture(monkeypatch) as (sessions, owner_id, client):
        monkeypatch.setattr(wallet, "private_manager", AsyncMock(return_value=owner_id))
        client.exchange_rate.side_effect = lambda source, target: Decimal(1) if target == "USD" else Decimal(90)
        async with sessions() as session:
            await wallet.adjust(session, owner_id, Decimal(20), "fund", "admin", "test credit")
            op = await wallet.quote(session, owner_id, 1, "private_weekly", "weekly", client)
            assert op.amount == Decimal(-15) and op.snapshot["period_days"] == 7
            op = await wallet.pay(session, owner_id, op.id)
            assert op.activation == "active", op.error
            from gramly_welcome.models import OwnerNotification
            receipts = list((await session.scalars(select(OwnerNotification).where(
                OwnerNotification.owner_id == owner_id,
                OwnerNotification.payload["ui"]["receipt_key"].astext == f"wallet:{op.id}",
            ))).all())
            assert len(receipts) == 1 and receipts[0].payload["ui"]["event"] == "active"
            assert not await session.scalar(select(OwnerNotification.id).where(
                OwnerNotification.dedupe_key == f"private-paid:{op.payment_id}:client"))
            private = await session.get(PrivateSubscription, owner_id)
            assert private is not None
            assert private.manager_owner_id == owner_id and private.renewal_enabled
            original_end = private.ends_at
            await set_private_renewal(session, owner_id, False)
            await session.commit()
            renewal = await session.get(WalletRenewal, (owner_id, "private_weekly"))
            assert renewal is not None
            assert not renewal.enabled and renewal.next_attempt is None
            assert not private.renewal_enabled and private.ends_at == original_end
            await wallet.toggle_renewal(session, owner_id, "private_weekly", True, "wallet-resume")
            assert private.renewal_enabled and renewal.enabled
            account = await session.get(WalletAccount, owner_id)
            assert account is not None
            assert account.balance == Decimal(5)


@PG
@pytest.mark.asyncio
async def test_external_purchase_stops_previous_wallet_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    async with fixture(monkeypatch) as (sessions, owner_id, client):
        async with sessions() as session:
            await wallet.adjust(session, owner_id, Decimal(20), "fund", "admin", "test credit")
            op = await wallet.quote(session, owner_id, 1, "business", "wallet-buy", client)
            await wallet.pay(session, owner_id, op.id)
            plan = await session.scalar(select(Plan).where(Plan.slug == "business"))
            assert plan is not None
            external = await finance.create_payment(session, owner_id=owner_id, plan=plan, provider="crypto_pay", amount_rub=Decimal(900))
            await session.commit()
            await finance.settle_payment(session, payment_id=external.id, provider_invoice_id=str(uuid.uuid4()),
                paid_at=datetime.now(UTC), original_amount=Decimal(10), original_currency="USDT", paid_asset="USDT", exchange_rate_rub=Decimal(90))
            row = await session.get(WalletRenewal, (owner_id, "business"))
            assert row is not None
            assert not row.enabled and row.next_attempt is None
            account = await session.get(WalletAccount, owner_id)
            assert account is not None
            assert account.balance == Decimal(10)


@PG
@pytest.mark.asyncio
@pytest.mark.parametrize("activation_fails", [False, True])
async def test_charge_refund_is_compensating_and_cannot_activate_later(monkeypatch: pytest.MonkeyPatch, activation_fails: bool) -> None:
    from gramly_welcome.models import Payment
    async with fixture(monkeypatch) as (sessions, owner_id, client):
        if activation_fails:
            monkeypatch.setattr(wallet, "settle_payment", AsyncMock(side_effect=RuntimeError("failure")))
        async with sessions() as session:
            await wallet.adjust(session, owner_id, Decimal(20), "fund", "admin", "test credit")
            original = await wallet.quote(session, owner_id, 1, "business", "buy", client)
            await wallet.pay(session, owner_id, original.id)
            compensation = await wallet.adjust(session, owner_id, Decimal(10), "refund", "admin", "Refund accepted charge", kind="refund", original_id=original.id)
            assert compensation.status == "succeeded" and original.status == "succeeded"
            assert original.activation == "compensated"
            account = await session.get(WalletAccount, owner_id)
            assert account is not None
            assert account.balance == 20
            payment = await session.get(Payment, original.payment_id)
            assert payment is not None
            assert payment.status == ("failed" if activation_fails else "refunded")
            await wallet.activate(session, original.id)
            assert original.activation == "compensated"
            renewal = await session.get(WalletRenewal, (owner_id, "business"))
            assert renewal is None or not renewal.enabled


@PG
@pytest.mark.asyncio
async def test_old_consent_replay_cannot_reenable_after_later_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    async with fixture(monkeypatch) as (sessions, owner_id, client):
        async with sessions() as session:
            await wallet.adjust(session, owner_id, Decimal(20), "fund", "admin", "test credit")
            op = await wallet.quote(session, owner_id, 1, "business", "buy", client)
            await wallet.pay(session, owner_id, op.id)
            long_source = "mini-app:" + "a" * 128
            await wallet.toggle_renewal(session, owner_id, "business", True, long_source)
            await wallet.toggle_renewal(session, owner_id, "business", False, "later-off")
            row = await wallet.toggle_renewal(session, owner_id, "business", True, long_source)
            assert not row.enabled and row.next_attempt is None
            with pytest.raises(finance.FinanceError):
                await wallet.toggle_renewal(session, owner_id, "business", False, long_source)
