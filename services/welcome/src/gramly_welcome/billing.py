from __future__ import annotations

import hashlib
import json
import random
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast

from gramly_gateways import DESCRIPTION
from sqlalchemy import delete, exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .commercial import feature_flag_enabled, payment_method_ready
from .content_service import has_long_published_welcome
from .crypto_pay import CryptoInvoice, CryptoPayClient, CryptoPayError
from .finance import (
    PAYMENT_SETTLEMENT_GRACE,
    FinanceError,
    SettlementResult,
    create_payment,
    settle_payment,
)
from .models import (
    EventLog,
    FinancialLedgerEntry,
    ManagedBot,
    Owner,
    OwnerNotification,
    Payment,
    PaymentEvent,
    Plan,
    Subscription,
    SubscriptionReminder,
)

PAYMENT_RECONCILE_MAX_BACKOFF_SECONDS = 900


async def _reusable_checkout(
    session: AsyncSession,
    *,
    owner_id: int,
    plan_id: int,
    provider: str,
    surface: str,
    offer: str = "business",
    period_days: int = 30,
) -> Payment | None:
    now = datetime.now(UTC)
    return cast(
        Payment | None,
        await session.scalar(
            select(Payment)
            .where(
                Payment.owner_id == owner_id,
                Payment.plan_id == plan_id,
                Payment.offer == offer,
                Payment.period_days == period_days,
                Payment.provider == provider,
                Payment.status == "created",
                Payment.expires_at > now,
                Payment.invoice_url != "",
                Payment.provider_payload["surface"].astext == surface,
            )
            .order_by(Payment.id.desc())
            .limit(1)
        ),
    )


async def business_plan(session: AsyncSession) -> Plan:
    plan = await session.scalar(select(Plan).where(Plan.slug == "business", Plan.is_active.is_(True)))
    if plan is None:
        raise FinanceError("Business plan is unavailable")
    return plan


async def create_crypto_checkout(
    session: AsyncSession, owner_id: int, client: CryptoPayClient, *, surface: str,
    months: int = 1, offer: str = "business",
) -> Payment:
    from .billing_offers import business_quote
    from .private_subscriptions import private_manager
    if not await feature_flag_enabled(session, f"crypto_pay_{surface}_checkout"):
        raise FinanceError("Crypto Pay checkout is disabled")
    if offer not in {"business", "private_weekly"} or (offer == "private_weekly" and months != 1):
        raise FinanceError("Unsupported offer")
    plan = await business_plan(session)
    if not payment_method_ready(plan, "crypto_pay") or plan.price_rub is None:
        raise FinanceError("Crypto Pay price is not configured")
    snapshot = business_quote(plan, months)
    manager_id = await private_manager(session) if offer == "private_weekly" else None
    if offer == "private_weekly" and manager_id is None:
        raise FinanceError("Private service is unavailable")
    days = 7 if offer == "private_weekly" else int(snapshot["period_days"])
    reusable = await _reusable_checkout(session, owner_id=owner_id, plan_id=plan.id,
                                       provider="crypto_pay", surface=surface, offer=offer, period_days=days)
    if reusable is not None:
        return reusable
    await session.commit()
    if offer == "private_weekly":
        rate = await client.usd_rub_rate()
        snapshot = {"offer": offer, "period_days": 7, "fiat": "USD", "amount": "15.00",
                    "usd_rub_rate": str(rate), "manager_owner_id": manager_id, "surface": surface}
        amount = Decimal("15") * rate
    else:
        amount = Decimal(str(snapshot["rub"]))
        snapshot.update(fiat="RUB", amount=str(amount), surface=surface)
    payment = await create_payment(session, owner_id=owner_id, plan=plan, provider="crypto_pay",
                                   amount_rub=amount, period_days=days, offer=offer, purchase_snapshot=snapshot)
    await session.commit()
    if offer == "private_weekly":
        invoice = await client.create_invoice(amount_rub=Decimal("15"), fiat="USD",
            payload=str(payment.checkout_token), description=DESCRIPTION)
    else:
        invoice = await client.create_invoice(amount_rub=payment.amount_rub,
            payload=str(payment.checkout_token), description=DESCRIPTION)
    payment.provider_invoice_id = invoice.invoice_id
    payment.invoice_url = invoice.mini_app_invoice_url if surface == "mini_app" else invoice.bot_invoice_url
    payment.provider_payload = {"currency_type": invoice.currency_type, "fiat": invoice.fiat, "surface": surface}
    await session.commit()
    return payment


async def create_stars_checkout(
    session: AsyncSession, owner_id: int, *, surface: str = "bot", months: int = 1,
) -> Payment:
    from .billing_offers import business_quote
    if not await feature_flag_enabled(session, "telegram_stars_checkout"):
        raise FinanceError("Telegram Stars checkout is disabled")
    plan = await business_plan(session)
    if not payment_method_ready(plan, "telegram_stars") or plan.referral_base_rub is None:
        raise FinanceError("Telegram Stars price is not configured")
    snapshot = business_quote(plan, months)
    days = int(snapshot["period_days"])
    reusable = await _reusable_checkout(session, owner_id=owner_id, plan_id=plan.id,
                                       provider="telegram_stars", surface=surface, period_days=days)
    if reusable is not None:
        return reusable
    snapshot["surface"] = surface
    payment = await create_payment(session, owner_id=owner_id, plan=plan, provider="telegram_stars",
        amount_rub=Decimal(str(snapshot["referral_base_rub"])), original_amount=Decimal(str(snapshot["xtr"])),
        original_currency="XTR", period_days=days, purchase_snapshot=snapshot)
    payment.provider_payload = {"surface": surface}
    await session.commit()
    return payment


async def reconcile_one_expired_payment(
    session: AsyncSession, client: CryptoPayClient | None
) -> tuple[str, str] | None:
    """Expire one checkout safely while serialising concurrent billing workers."""

    now = datetime.now(UTC)
    payment = await session.scalar(
        select(Payment)
        .where(
            Payment.status == "created",
            Payment.provider.in_(("crypto_pay", "telegram_stars")),
            Payment.expires_at <= now,
            or_(Payment.reconcile_after.is_(None), Payment.reconcile_after <= now),
        )
        .order_by(Payment.expires_at, Payment.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if payment is None:
        return None
    if payment.provider == "crypto_pay" and payment.provider_invoice_id:
        if client is None:
            # Never expire a Crypto Pay invoice without consulting the provider.
            # A missing runtime secret is an operational outage, not proof that the
            # customer did not pay.
            payment.reconcile_attempts += 1
            payment.reconcile_after = now + timedelta(minutes=5)
            await session.commit()
            return payment.provider, "retry"
        claim_until = now + timedelta(seconds=60)
        payment.reconcile_after = claim_until
        invoice_id = payment.provider_invoice_id
        payment_id = payment.id
        await session.commit()
        try:
            invoice = await client.get_invoice(invoice_id)
        except CryptoPayError:
            invoice = None
        payment = await session.scalar(select(Payment).where(Payment.id == payment_id)
            .with_for_update().execution_options(populate_existing=True))
        if payment is None or payment.status != "created" or payment.reconcile_after != claim_until:
            return "crypto_pay", "superseded"
        try:
            if invoice is None:
                raise CryptoPayError("Invoice verification unavailable")
            if invoice.status == "paid":
                await verify_and_settle_crypto_invoice(
                    session, client, payment.provider_invoice_id, invoice=invoice
                )
                return payment.provider, "settled"
            if invoice.status not in {"expired", "failed"}:
                payment.reconcile_attempts += 1
                payment.reconcile_after = now + timedelta(seconds=30)
                payment.provider_payload = safe_invoice_snapshot(invoice)
                await session.commit()
                return payment.provider, "pending"
            payment.provider_payload = safe_invoice_snapshot(invoice)
        except (CryptoPayError, FinanceError):
            payment.reconcile_attempts += 1
            delay = min(
                PAYMENT_RECONCILE_MAX_BACKOFF_SECONDS,
                15 * (2 ** min(payment.reconcile_attempts - 1, 6)),
            )
            payment.reconcile_after = now + timedelta(seconds=delay)
            await session.commit()
            return payment.provider, "retry"
    payment.status = "expired"
    payment.reconcile_after = None
    await session.commit()
    return payment.provider, "expired"


async def purge_one_terminal_payment(session: AsyncSession) -> str | None:
    """Delete one safely-retained dead checkout without touching financial history."""

    cutoff = datetime.now(UTC) - PAYMENT_SETTLEMENT_GRACE
    payment = await session.scalar(
        select(Payment)
        .where(
            Payment.status.in_(("expired", "failed")),
            Payment.provider.in_(("crypto_pay", "telegram_stars")),
            Payment.expires_at <= cutoff,
            ~exists(
                select(FinancialLedgerEntry.id).where(
                    FinancialLedgerEntry.payment_id == Payment.id
                )
            ),
            ~exists(
                select(Subscription.id).where(
                    Payment.provider_invoice_id.is_not(None),
                    Subscription.external_reference == Payment.provider_invoice_id,
                )
            ),
        )
        .order_by(Payment.expires_at, Payment.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if payment is None:
        return None
    provider = payment.provider
    await session.delete(payment)
    await session.commit()
    return provider


def payment_token_from_payload(payload: str) -> uuid.UUID:
    try:
        return uuid.UUID(payload)
    except ValueError as exc:
        raise FinanceError("Invalid checkout payload") from exc


async def verify_and_settle_crypto_invoice(
    session: AsyncSession,
    client: CryptoPayClient,
    invoice_id: str,
    *,
    invoice: CryptoInvoice | None = None,
) -> SettlementResult:
    invoice = invoice or await client.get_invoice(invoice_id)
    if invoice.invoice_id != invoice_id:
        raise FinanceError("Invoice reference mismatch")
    if invoice.payload.startswith("wallet:"):
        from .wallet import settle_top_up
        await settle_top_up(session, invoice)
        return SettlementResult(0, False, Decimal("0.00"))
    if invoice.status != "paid" or invoice.currency_type != "fiat":
        raise FinanceError("Invoice is not a paid fiat invoice")
    token = payment_token_from_payload(invoice.payload)
    payment = await session.scalar(
        select(Payment).where(Payment.checkout_token == token, Payment.provider == "crypto_pay")
    )
    if payment is None or payment.provider_invoice_id != invoice.invoice_id:
        raise FinanceError("Invoice does not match a Gramly checkout")
    expected_fiat = payment.purchase_snapshot.get("fiat", "RUB")
    expected_amount = Decimal(str(payment.purchase_snapshot.get("amount", payment.amount_rub)))
    if invoice.fiat != expected_fiat or invoice.amount != expected_amount:
        raise FinanceError("Invoice currency or amount mismatch")
    paid_at_raw = invoice.raw.get("paid_at")
    paid_at = (
        datetime.fromisoformat(str(paid_at_raw).replace("Z", "+00:00"))
        if paid_at_raw
        else datetime.now(UTC)
    )
    if paid_at.tzinfo is None:
        paid_at = paid_at.replace(tzinfo=UTC)
    return await settle_payment(
        session,
        payment_id=payment.id,
        provider_invoice_id=invoice.invoice_id,
        paid_at=paid_at,
        original_amount=invoice.amount if payment.offer == "private_weekly" else invoice.paid_amount or invoice.amount,
        original_currency="USD" if payment.offer == "private_weekly" else invoice.paid_asset or "RUB",
        paid_asset=invoice.paid_asset,
        exchange_rate_rub=Decimal(str(payment.purchase_snapshot["usd_rub_rate"])) if payment.offer == "private_weekly" else invoice.paid_fiat_rate,
        verified_payload=safe_invoice_snapshot(invoice),
    )


async def settle_stars_payment(
    session: AsyncSession,
    *,
    payload: str,
    telegram_payment_charge_id: str,
    stars: int,
    paid_at: datetime | None = None,
    is_recurring: bool = True,
) -> SettlementResult:
    token = payment_token_from_payload(payload)
    payment = await session.scalar(
        select(Payment).where(Payment.checkout_token == token, Payment.provider == "telegram_stars").with_for_update().execution_options(populate_existing=True)
    )
    if payment is None or payment.original_amount != Decimal(stars):
        raise FinanceError("Stars payment does not match checkout")
    settled = await session.scalar(
        select(Payment).where(
            Payment.provider == "telegram_stars",
            Payment.provider_invoice_id == telegram_payment_charge_id,
        )
    )
    if settled is not None:
        return SettlementResult(settled.id, True, Decimal("0.00"))
    if payment.status == "paid":
        if not is_recurring or not payment.purchase_snapshot.get("recurring", payment.period_days == 30):
            raise FinanceError("One-time Stars checkout cannot renew")
        plan = await session.get(Plan, payment.plan_id)
        if plan is None:
            raise FinanceError("Business plan is unavailable")
        payment = await create_payment(
            session,
            owner_id=payment.owner_id,
            plan=plan,
            provider="telegram_stars",
            amount_rub=payment.amount_rub,
            original_amount=Decimal(stars),
            original_currency="XTR",
            period_days=payment.period_days,
            purchase_snapshot={**payment.purchase_snapshot, "stars_parent_charge": payment.provider_invoice_id},
        )
        await session.flush()
    return await settle_payment(
        session,
        payment_id=payment.id,
        provider_invoice_id=telegram_payment_charge_id,
        paid_at=paid_at or datetime.now(UTC),
        original_amount=Decimal(stars),
        original_currency="XTR",
        paid_asset="XTR",
        exchange_rate_rub=(payment.amount_rub / Decimal(stars)) if stars else None,
        verified_payload={"telegram_payment_charge_id": telegram_payment_charge_id},
    )


async def register_payment_event(
    session: AsyncSession,
    *,
    provider: str,
    event_key: str,
    provider_reference: str,
    raw_body: bytes,
) -> bool:
    event_id = await session.scalar(
        insert(PaymentEvent)
        .values(
            provider=provider,
            event_key=event_key,
            payload_hash=hashlib.sha256(raw_body).hexdigest(),
            provider_reference=provider_reference,
            status="received",
        )
        .on_conflict_do_nothing(constraint="uq_payment_event_provider_key")
        .returning(PaymentEvent.id)
    )
    await session.commit()
    return event_id is not None


async def complete_payment_event(
    session: AsyncSession, *, provider: str, event_key: str
) -> None:
    event = await session.scalar(
        select(PaymentEvent).where(
            PaymentEvent.provider == provider, PaymentEvent.event_key == event_key
        )
    )
    if event is not None:
        event.status = "processed"
        event.processed_at = datetime.now(UTC)
        event.lease_owner = None
        event.lease_expires_at = None
        event.error = ""
        await session.commit()


async def claim_payment_event(
    session: AsyncSession, *, worker_id: str, lease_seconds: int = 60
) -> PaymentEvent | None:
    now = datetime.now(UTC)
    event = await session.scalar(
        select(PaymentEvent)
        .where(
            PaymentEvent.provider == "crypto_pay",
            or_(
                (PaymentEvent.status.in_(("received", "retry")) & (PaymentEvent.available_at <= now)),
                (PaymentEvent.status == "processing") & (PaymentEvent.lease_expires_at < now),
            ),
        )
        .order_by(PaymentEvent.available_at, PaymentEvent.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if event is None:
        return None
    event.status = "processing"
    event.attempts += 1
    event.lease_owner = worker_id
    event.lease_expires_at = now + timedelta(seconds=lease_seconds)
    await session.commit()
    return event


async def retry_payment_event(
    session: AsyncSession, event_id: int, *, worker_id: str, error: str, max_attempts: int = 8
) -> None:
    event = await session.scalar(
        select(PaymentEvent).where(
            PaymentEvent.id == event_id,
            PaymentEvent.status == "processing",
            PaymentEvent.lease_owner == worker_id,
        )
    )
    if event is None:
        return
    if event.attempts >= max_attempts:
        event.status = "failed"
    else:
        cap = min(900, 2 ** min(event.attempts, 9))
        event.status = "retry"
        event.available_at = datetime.now(UTC) + timedelta(seconds=random.randint(1, cap))
    event.error = error[:500]
    event.lease_owner = None
    event.lease_expires_at = None
    await session.commit()


def safe_invoice_snapshot(invoice: CryptoInvoice) -> dict[str, object]:
    # Keep reconciliation data but intentionally exclude free-form comments and URLs.
    return {
        "invoice_id": invoice.invoice_id,
        "status": invoice.status,
        "amount": str(invoice.amount),
        "fiat": invoice.fiat,
        "paid_asset": invoice.paid_asset,
        "paid_amount": str(invoice.paid_amount) if invoice.paid_amount is not None else None,
        "paid_fiat_rate": (
            str(invoice.paid_fiat_rate) if invoice.paid_fiat_rate is not None else None
        ),
        "snapshot_hash": hashlib.sha256(
            json.dumps(invoice.raw, sort_keys=True, default=str).encode()
        ).hexdigest(),
    }


async def claim_due_reminder(
    session: AsyncSession,
) -> tuple[SubscriptionReminder, int, list[str]] | None:
    now = datetime.now(UTC)
    reminder = await session.scalar(
        select(SubscriptionReminder)
        .join(Subscription, Subscription.id == SubscriptionReminder.subscription_id)
        .where(
            SubscriptionReminder.status.in_(("pending", "retry")),
            SubscriptionReminder.due_at <= now,
            Subscription.status == "active",
            Subscription.ends_at.is_not(None),
            Subscription.ends_at > now,
        )
        .order_by(SubscriptionReminder.due_at, SubscriptionReminder.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if reminder is None:
        return None
    telegram_id = await session.scalar(
        select(Owner.telegram_id)
        .join(Subscription, Subscription.owner_id == Owner.id)
        .where(Subscription.id == reminder.subscription_id)
    )
    from .models import PrivateSubscription
    subscription = await session.get(Subscription, reminder.subscription_id)
    private = await session.get(PrivateSubscription, subscription.owner_id) if subscription is not None else None
    if private is not None and subscription is not None and subscription.ends_at is not None and private.ends_at >= subscription.ends_at:
        reminder.status = "sent"
        reminder.sent_at = now
        await session.commit()
        return None
    if telegram_id is None:
        reminder.status = "failed"
        reminder.last_error = "Subscription owner is unavailable"
        await session.commit()
        return None
    reminder.status = "processing"
    reminder.attempts += 1
    bot_names = list(
        (
            await session.scalars(
                select(ManagedBot.display_name)
                .join(Subscription, Subscription.owner_id == ManagedBot.owner_id)
                .where(Subscription.id == reminder.subscription_id, ManagedBot.is_active.is_(True))
                .order_by(ManagedBot.id)
            )
        ).all()
    )
    await session.commit()
    return reminder, int(telegram_id), [str(name) for name in bot_names]


async def expire_one_business_subscription(session: AsyncSession) -> bool:
    """Atomically downgrade one elapsed Business subscription to Free."""

    now = datetime.now(UTC)
    subscription = await session.scalar(
        select(Subscription)
        .join(Plan, Plan.id == Subscription.plan_id)
        .where(
            Plan.slug == "business",
            Subscription.status == "active",
            Subscription.ends_at.is_not(None),
            Subscription.ends_at <= now,
        )
        .order_by(Subscription.ends_at, Subscription.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if subscription is None:
        return False
    free_plan = await session.scalar(
        select(Plan).where(Plan.slug == "free", Plan.is_active.is_(True))
    )
    if free_plan is None:
        return False
    ended_at = subscription.ends_at
    bot_names = list(
        (
            await session.scalars(
                select(ManagedBot.display_name)
                .where(ManagedBot.owner_id == subscription.owner_id, ManagedBot.is_active.is_(True))
                .order_by(ManagedBot.id)
            )
        ).all()
    )
    subscription.plan_id = free_plan.id
    subscription.source = "free"
    subscription.status = "active"
    subscription.starts_at = now
    subscription.ends_at = None
    subscription.auto_renew = False
    subscription.external_reference = ""
    await session.execute(
        delete(SubscriptionReminder).where(
            SubscriptionReminder.subscription_id == subscription.id
        )
    )
    affected = ", ".join(str(name) for name in bot_names) or "подключённые боты"
    from .models import PrivateSubscription
    private = await session.get(PrivateSubscription, subscription.owner_id)
    if private is not None and private.starts_at <= now < private.ends_at:
        await session.commit()
        return True
    long_welcome = await has_long_published_welcome(session, subscription.owner_id)
    await session.execute(
        insert(OwnerNotification)
        .values(
            owner_id=subscription.owner_id,
            announcement_id=None,
            kind="subscription_change",
            dedupe_key=f"business-expired:{subscription.id}:{ended_at.isoformat() if ended_at else 'unknown'}",
            sequence=0,
            payload={
                "title": "Business завершён",
                "body": (
                    "Аккаунт автоматически переведён на Free. Приветственные цепочки продолжают "
                    f"работать, но реклама вернулась, а ротация приостановлена. Затронуто: {affected}. "
                    "После оплаты Business восстановится автоматически — настройки ротации сохранены."
                    + (
                        " Новые приветствия пока отправляют только первые 5 сообщений длинной цепочки. "
                        "Продлите Business, чтобы снова отправлялись все сообщения. "
                        "Уже начатые доставки завершатся полностью."
                        if long_welcome else ""
                    )
                ),
            },
            status="pending",
            attempts=0,
            due_at=now,
        )
        .on_conflict_do_nothing(constraint="uq_owner_notification_dedupe")
    )
    session.add(
        EventLog(
            owner_id=subscription.owner_id,
            event_type="business_subscription_expired",
            message="Business subscription downgraded to Free",
            context={
                "subscription_id": subscription.id,
                "ended_at": ended_at.isoformat() if ended_at else None,
                "affected_bots": len(bot_names),
            },
        )
    )
    await session.commit()
    return True


async def finish_reminder(
    session: AsyncSession, reminder_id: int, *, error: str | None = None
) -> None:
    reminder = await session.scalar(
        select(SubscriptionReminder)
        .where(SubscriptionReminder.id == reminder_id)
        .with_for_update()
    )
    if reminder is None or reminder.status != "processing":
        return
    if error is None:
        reminder.status = "sent"
        reminder.sent_at = datetime.now(UTC)
    elif reminder.attempts >= 8:
        reminder.status = "failed"
        reminder.last_error = error[:500]
    else:
        reminder.status = "retry"
        reminder.last_error = error[:500]
        reminder.due_at = datetime.now(UTC) + timedelta(
            seconds=min(3600, 15 * (2 ** max(0, reminder.attempts - 1)))
        )
    await session.commit()
