"""Financial lifecycle against an isolated PostgreSQL schema and fake providers."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from gramly_welcome import billing, finance, owner_reply, private_subscriptions
from gramly_welcome.billing_offers import business_quote, stars_invoice_options
from gramly_welcome.commercial import access_for_owner
from gramly_welcome.config import get_settings
from gramly_welcome.crypto_pay import parse_invoice
from gramly_welcome.models import (
    Base,
    FeatureFlag,
    Owner,
    OwnerNotification,
    Payment,
    Plan,
    PrivateSubscription,
    StarsRenewalCancellation,
    Subscription,
)
from gramly_welcome.workers import billing as worker
from gramly_welcome.workers import notifications
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def check() -> dict[str, object]:
    url = make_url(os.getenv("WELCOME_TEST_DATABASE_URL") or get_settings().database_url)
    assert url.database in {"gramly_welcome_test", "gramly_welcome_staging"}, "Isolated test database required"
    schema = "private_smoke_" + uuid4().hex
    engine = create_async_engine(url, pool_size=2, max_overflow=0,
        connect_args={"server_settings": {"search_path": schema, "statement_timeout": "2000"}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    provider_calls = []

    class Crypto:
        async def usd_rub_rate(self):
            assert engine.pool.checkedout() == 0
            return Decimal(90)

        async def create_invoice(self, **kwargs):
            assert engine.pool.checkedout() == 0
            provider_calls.append(kwargs)
            return parse_invoice({"invoice_id": str(len(provider_calls)), "status": "active",
                "amount": str(kwargs["amount_rub"]), "fiat": kwargs.get("fiat", "RUB"),
                "currency_type": "fiat", "payload": kwargs["payload"],
                "bot_invoice_url": "https://t.me/synthetic", "mini_app_invoice_url": "https://t.me/synthetic"})

    async def settle(payment_id: int, paid_at: datetime):
        async with sessions() as session:
            p = await session.get(Payment, payment_id)
            assert p is not None
            invoice = parse_invoice({"invoice_id": p.provider_invoice_id, "status": "paid",
                "amount": p.purchase_snapshot.get("amount", str(p.amount_rub)),
                "fiat": p.purchase_snapshot.get("fiat", "RUB"), "currency_type": "fiat",
                "payload": str(p.checkout_token), "paid_at": paid_at.isoformat()})
            return await billing.verify_and_settle_crypto_invoice(session, Crypto(), str(p.provider_invoice_id), invoice=invoice)

    try:
        async with engine.begin() as c:
            await c.execute(text(f'CREATE SCHEMA "{schema}"'))
            await c.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add_all([Owner(id=1, telegram_id=1, first_name="Synthetic client"), Owner(id=2, telegram_id=2)])
            plan = Plan(id=2, slug="business", display_name="Business", max_bots=15, max_channels=150,
                monthly_delivery_operations=250000, media_storage_bytes=1000000, entitlements={"rotation": True},
                price_rub=Decimal("419.99"), price_xtr=101, referral_base_rub=Decimal("419.99"),
                crypto_pay_enabled=True, stars_enabled=True)
            session.add_all([plan, Plan(id=1, slug="free", display_name="Free", max_bots=1, max_channels=1,
                monthly_delivery_operations=100, media_storage_bytes=1000)])
            session.add_all([FeatureFlag(key=key, enabled=True, config={"manager_owner_id": 2}) for key in
                ["crypto_pay_bot_checkout", "crypto_pay_mini_app_checkout", "telegram_stars_checkout", "private_weekly_checkout"]])
        assert [business_quote(plan, m)["xtr"] for m in [1,3,6,12]] == [101,288,545,1030]
        assert business_quote(plan, 3)["rub"] == "1196.97"
        async with sessions() as session:
            long = await billing.create_stars_checkout(session, 1, months=3)
            assert "subscription_period" not in stars_invoice_options(long)
            monthly = await billing.create_stars_checkout(session, 1)
            assert stars_invoice_options(monthly)["subscription_period"] == 2592000
            await billing.settle_stars_payment(session, payload=str(monthly.checkout_token),
                telegram_payment_charge_id="first-month", stars=101, paid_at=now, is_recurring=True)
            await billing.settle_stars_payment(session, payload=str(monthly.checkout_token),
                telegram_payment_charge_id="second-month", stars=101, paid_at=now, is_recurring=True)
            plan.price_xtr = 500
            await session.commit()
            assert stars_invoice_options(long)["prices"][0].amount == 288
            old_end = (await session.scalar(select(Subscription).where(Subscription.owner_id==1))).ends_at
            await billing.settle_stars_payment(session, payload=str(long.checkout_token),
                telegram_payment_charge_id="long-once", stars=288, paid_at=now, is_recurring=False)
            sub = await session.scalar(select(Subscription).where(Subscription.owner_id==1))
            assert sub.ends_at == old_end + timedelta(days=90) and not sub.auto_renew
            assert await session.get(StarsRenewalCancellation, "first-month")
            duplicate = await billing.settle_stars_payment(session, payload=str(long.checkout_token),
                telegram_payment_charge_id="long-once", stars=288, is_recurring=False)
            assert duplicate.duplicate
            monthly_token = str(monthly.checkout_token)
            try:
                await billing.settle_stars_payment(session, payload=str(long.checkout_token),
                    telegram_payment_charge_id="bad-renewal", stars=288, is_recurring=True)
            except finance.FinanceError:
                await session.rollback()
            else:
                raise AssertionError("One-off Stars became recurring")
            await billing.settle_stars_payment(session, payload=monthly_token,
                telegram_payment_charge_id="late-month", stars=101, paid_at=now, is_recurring=True)
            sub = await session.scalar(select(Subscription).where(Subscription.owner_id==1))
            assert not sub.auto_renew, "Late monthly payment reversed cancellation"
        async with sessions() as session:
            weekly = await billing.create_crypto_checkout(session, 1, Crypto(), surface="bot", offer="private_weekly")
            assert weekly.amount_rub == Decimal(1350) and provider_calls[-1]["fiat"] == "USD"
            assert provider_calls[-1]["amount_rub"] == Decimal(15)
        first, duplicate = await asyncio.gather(settle(weekly.id, now), settle(weekly.id, now))
        assert first.duplicate != duplicate.duplicate
        async with sessions() as session:
            row = await session.get(PrivateSubscription, 1)
            assert row.ends_at == now + timedelta(days=7)
            stored = await session.get(Payment, weekly.id)
            assert stored.original_currency == "USD" and stored.original_amount == 15 and stored.exchange_rate_rub == 90
            assert await session.scalar(select(func.count(OwnerNotification.id)).where(OwnerNotification.dedupe_key.startswith("private"))) == 2
            assert set((await session.scalars(select(OwnerNotification.owner_id).where(OwnerNotification.dedupe_key.startswith("private")))).all()) == {1, 2}
            assert (await access_for_owner(session, 1)).plan_slug == "business"
            await private_subscriptions.set_private_renewal(session, 1, False)
            await session.rollback()
            await session.refresh(row)
            assert row.renewal_enabled, "Rollback lost subscription setting"
            await private_subscriptions.set_private_renewal(session, 1, False)
            await session.commit()
            await private_subscriptions.set_private_renewal(session, 1, False)
            await session.commit()
            assert await session.scalar(select(func.count(OwnerNotification.id)).where(OwnerNotification.dedupe_key.startswith("private"))) == 4
            assert row.ends_at == now + timedelta(days=7)
            await private_subscriptions.set_private_renewal(session, 1, True)
            await session.commit()
            # A new invoice is independent of an already paid invoice.
            early = await billing.create_crypto_checkout(session, 1, Crypto(), surface="bot", offer="private_weekly")
        await settle(early.id, now + timedelta(days=1))
        async with sessions() as session:
            row = await session.get(PrivateSubscription, 1)
            assert row.ends_at == now + timedelta(days=14)
            row.notice_due_at = now - timedelta(seconds=1)
            row.ends_at = now - timedelta(seconds=1)
            row.starts_at = now - timedelta(days=7)
            await session.commit()
            claimed = await private_subscriptions.claim_private_notice(session, "attempt-1")
            assert claimed is not None
            await private_subscriptions.finish_private_notice(session, claimed, "attempt-1", provider_available=False)
            await session.refresh(row)
            assert row.payment_check_pending and row.expiry_notified_at is None
            row.notice_due_at = now - timedelta(seconds=1)
            await session.commit()
            claimed = await private_subscriptions.claim_private_notice(session, "attempt-2")
            await private_subscriptions.finish_private_notice(session, claimed, "attempt-1", provider_available=True)
            await session.refresh(row)
            assert row.expiry_notified_at is None, "Late worker completed another lease"
            await private_subscriptions.finish_private_notice(session, claimed, "attempt-2", provider_available=True)
            await session.refresh(row)
            assert row.expiry_notified_at is not None
            assert (await access_for_owner(session, 1)).plan_slug == "business", "Weekly expiry removed normal Business"
            late = await billing.create_crypto_checkout(session, 1, Crypto(), surface="bot", offer="private_weekly")
        await settle(late.id, now)
        async with sessions() as session:
            row = await session.get(PrivateSubscription, 1)
            assert row.ends_at == now + timedelta(days=7)
            # Only the weekly period remains. It supplies all existing Business limits.
            sub = await session.scalar(select(Subscription).where(Subscription.owner_id == 1))
            sub.ends_at = now - timedelta(seconds=1)
            sub.starts_at = now - timedelta(days=30)
            await session.commit()
            assert await billing.expire_one_business_subscription(session)
            assert (await access_for_owner(session, 1)).plan_slug == "business"
        sent_to = []
        class Telegram:
            async def send_message(self, chat_id, *args, **kwargs):
                assert engine.pool.checkedout() == 0, "Notification held DB connection"
                sent_to.append(chat_id)
                return SimpleNamespace(message_id=len(sent_to))

            async def edit_user_star_subscription(self, **kwargs):
                assert engine.pool.checkedout() == 0, "Cancellation held DB transaction"
                assert kwargs["is_canceled"] is True
        with patch.object(worker, "session_factory", sessions), patch.object(worker, "interface_bot", return_value=Telegram()):
            assert await worker.process_stars_cancellation("cancel-worker")
        with patch.object(notifications, "session_factory", sessions), patch.object(notifications, "interface_bot", return_value=Telegram()), patch.object(owner_reply, "owner_engine", return_value=engine):
            for _ in range(30):
                if not await notifications.process_one():
                    break
            else:
                raise AssertionError("Notification queue did not drain")
        assert set(sent_to) == {1, 2}
        async with sessions() as session:
            assert (await session.get(StarsRenewalCancellation, "first-month")).status == "sent"
        return {"checked": "prices, subscriptions, duplicate payment, rollback, notices, outage, leases, Stars cancellation", "external_provider_calls": 0}
    finally:
        async with engine.begin() as c:
            # Schema teardown can outlast the business-query budget on a shared CI runner.
            await c.execute(text("SET LOCAL statement_timeout = '15s'"))
            await c.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(check())))
