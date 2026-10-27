from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from gramly_welcome import billing, finance
from gramly_welcome.commercial import access_for_owner, ensure_free_access
from gramly_welcome.learning import claim_notification, finish_notification
from gramly_welcome.models import (
    EventLog,
    Owner,
    OwnerNotification,
    Plan,
    Subscription,
    SubscriptionReminder,
)
from gramly_welcome.workers import notifications

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required",
)]
NOW = datetime(2000, 1, 1, tzinfo=UTC)
Fixture = tuple[async_sessionmaker[AsyncSession], int, int]


class FixedClock:
    @classmethod
    def now(cls, tz: object = None) -> datetime:
        return NOW


@pytest.fixture
async def subscription_db(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Fixture]:
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(billing, "datetime", FixedClock)
    monkeypatch.setattr(finance, "datetime", FixedClock)
    owner_id = 0
    try:
        async with sessions() as session:
            owner = Owner(telegram_id=-(uuid.uuid4().int % 1_000_000_000))
            session.add(owner)
            await session.flush()
            owner_id = owner.id
            plan = await session.scalar(select(Plan).where(Plan.slug == "business"))
            assert plan is not None
            subscription = Subscription(
                owner_id=owner.id, plan_id=plan.id, source="manual", status="active",
                starts_at=NOW - timedelta(days=30), ends_at=NOW,
                external_reference="original-period",
            )
            session.add(subscription)
            await session.commit()
            yield sessions, owner.id, subscription.id
    finally:
        if owner_id:
            async with sessions() as session, session.begin():
                await session.execute(delete(Owner).where(Owner.id == owner_id))
        await engine.dispose()


async def notification_count(session: AsyncSession, owner_id: int) -> int:
    return int(await session.scalar(select(func.count(OwnerNotification.id)).where(
        OwnerNotification.owner_id == owner_id,
        OwnerNotification.dedupe_key.startswith("business-expired:"),
    )) or 0)


async def test_add_bot_initialization_preserves_expired_period_and_notifies_once(
    subscription_db: Fixture,
) -> None:
    sessions, owner_id, subscription_id = subscription_db
    async with sessions() as session:
        assert (await access_for_owner(session, owner_id, now=NOW - timedelta(microseconds=1))).plan_slug == "business"
        assert (await ensure_free_access(session, owner_id, now=NOW)).plan_slug == "free"
        await session.commit()  # The add-bot owner action commits before billing claims it.
        subscription = await session.get(Subscription, subscription_id)
        assert subscription is not None
        assert subscription.ends_at == NOW and subscription.external_reference == "original-period"
        session.add(SubscriptionReminder(
            subscription_id=subscription_id, days_before=1,
            due_at=NOW - timedelta(days=1), status="sent",
        ))
        await session.commit()
        assert await billing.expire_one_business_subscription(session)
        assert not await billing.expire_one_business_subscription(session)
        await session.refresh(subscription)
        free_id = await session.scalar(select(Plan.id).where(Plan.slug == "free"))
        assert subscription.plan_id == free_id and subscription.ends_at is None
        assert not subscription.auto_renew and subscription.source == "free"
        assert await notification_count(session, owner_id) == 1
        notification = await session.scalar(select(OwnerNotification).where(OwnerNotification.owner_id == owner_id))
        assert notification is not None and notification.status == "pending"
        assert notification.dedupe_key == f"business-expired:{subscription_id}:{NOW.isoformat()}"
        assert await session.scalar(select(func.count(SubscriptionReminder.id)).where(
            SubscriptionReminder.subscription_id == subscription_id,
        )) == 0
        assert await session.scalar(select(func.count(EventLog.id)).where(
            EventLog.owner_id == owner_id, EventLog.event_type == "business_subscription_expired",
        )) == 1


async def test_expiry_waits_for_add_bot_action_then_keeps_notification(
    subscription_db: Fixture,
) -> None:
    sessions, owner_id, _ = subscription_db
    async with sessions() as add_bot, sessions() as expiry:
        assert (await ensure_free_access(add_bot, owner_id, now=NOW)).plan_slug == "free"
        assert not await asyncio.wait_for(billing.expire_one_business_subscription(expiry), 2)
        await expiry.rollback()
        await add_bot.commit()
        assert await billing.expire_one_business_subscription(expiry)
        assert await notification_count(expiry, owner_id) == 1


@pytest.mark.parametrize("expiry_first", [False, True])
async def test_payment_renewal_and_expiry_preserve_paid_period(
    subscription_db: Fixture, expiry_first: bool,
) -> None:
    sessions, owner_id, subscription_id = subscription_db
    async with sessions() as payment_session, sessions() as expiry_session:
        plan = await payment_session.scalar(select(Plan).where(Plan.slug == "business"))
        assert plan is not None
        payment = await finance.create_payment(
            payment_session, owner_id=owner_id, plan=plan,
            provider="crypto_pay", amount_rub=Decimal("1000"),
        )
        await payment_session.commit()
        if expiry_first:
            assert await billing.expire_one_business_subscription(expiry_session)
        else:
            # Settlement holds this same row lock. Expiry skips it rather than
            # observing an old period while the renewal transaction is running.
            await payment_session.scalar(select(Subscription).where(
                Subscription.id == subscription_id,
            ).with_for_update())
            assert not await asyncio.wait_for(billing.expire_one_business_subscription(expiry_session), 2)
            await expiry_session.rollback()
        async def settle() -> finance.SettlementResult:
            return await finance.settle_payment(
                payment_session, payment_id=payment.id,
                provider_invoice_id=f"synthetic-{payment.id}",
                paid_at=NOW, original_amount=Decimal("10"), original_currency="USDT",
                paid_asset="USDT", exchange_rate_rub=Decimal("100"),
            )

        assert not (await settle()).duplicate
        assert (await settle()).duplicate
        assert await payment_session.scalar(select(func.count(OwnerNotification.id)).where(
            OwnerNotification.dedupe_key == f"payment-receipt:{payment.id}")) == 1
        subscription = await payment_session.get(Subscription, subscription_id, populate_existing=True)
        assert subscription is not None and subscription.ends_at == NOW + timedelta(days=30)
        assert (await access_for_owner(payment_session, owner_id, now=NOW)).plan_slug == "business"
        assert not await billing.expire_one_business_subscription(expiry_session)
        assert await notification_count(expiry_session, owner_id) == int(expiry_first)


async def test_expiry_notification_worker_sends_with_fake_telegram(
    subscription_db: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions, owner_id, _ = subscription_db
    async with sessions() as session:
        assert await billing.expire_one_business_subscription(session)
    sender = AsyncMock()
    sender.send_message.return_value = SimpleNamespace(message_id=999)
    monkeypatch.setattr(notifications, "session_factory", sessions)
    monkeypatch.setattr(notifications, "interface_bot", lambda: sender)

    async def claim(
        session: AsyncSession, worker_id: str, *, lease_seconds: int,
    ) -> tuple[OwnerNotification, int] | None:
        return await claim_notification(session, worker_id, now=NOW, lease_seconds=lease_seconds)

    monkeypatch.setattr(notifications, "claim_notification", claim)
    assert await notifications.process_one()
    sender.send_message.assert_awaited_once()
    assert "Business завершён" in sender.send_message.call_args.args[1]
    async with sessions() as session:
        notification = await session.scalar(select(OwnerNotification).where(OwnerNotification.owner_id == owner_id))
        assert notification is not None and notification.status == "sent" and notification.sent_at is not None


@pytest.mark.parametrize("same_worker", [False, True])
@pytest.mark.parametrize("stale_error", [None, "old timeout"])
async def test_reclaimed_notification_ignores_stale_success_and_failure(
    subscription_db: Fixture, same_worker: bool, stale_error: str | None,
) -> None:
    sessions, owner_id, _ = subscription_db
    worker = "worker-a" if same_worker else "worker-b"
    async with sessions() as session:
        assert await billing.expire_one_business_subscription(session)
        first = await claim_notification(session, "worker-a", now=NOW, lease_seconds=1)
        assert first is not None
        notification_id, original_attempt = first[0].id, first[0].attempts
        second = await claim_notification(session, worker, now=NOW + timedelta(seconds=2), lease_seconds=1)
        assert second is not None and second[0].id == notification_id
        attempt = second[0].attempts
        assert attempt == original_attempt + 1
        await finish_notification(
            session, notification_id, worker_id="worker-a", attempt=original_attempt,
            error=stale_error, now=NOW + timedelta(seconds=2),
        )
        await session.refresh(second[0])
        assert second[0].status == "processing" and second[0].lease_owner == worker
        await finish_notification(
            session, notification_id, worker_id=worker, attempt=attempt,
            error="temporary", now=NOW + timedelta(seconds=2),
        )
        third = await claim_notification(session, worker, now=NOW + timedelta(minutes=2))
        assert third is not None and third[0].id == notification_id
        await finish_notification(
            session, notification_id, worker_id=worker, attempt=third[0].attempts,
            now=NOW + timedelta(minutes=2),
        )
        await finish_notification(
            session, notification_id, worker_id="worker-a", attempt=original_attempt,
            error=stale_error, now=NOW + timedelta(minutes=3),
        )
        await session.refresh(third[0])
        assert third[0].status == "sent" and third[0].lease_owner is None
        assert await notification_count(session, owner_id) == 1
