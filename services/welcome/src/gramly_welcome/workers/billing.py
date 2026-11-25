from __future__ import annotations

import asyncio
import logging
import signal
import socket
import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal

from aiogram.exceptions import TelegramAPIError
from prometheus_client import start_http_server
from sqlalchemy import or_, select

from ..billing import (
    claim_due_reminder,
    claim_payment_event,
    complete_payment_event,
    expire_one_business_subscription,
    finish_reminder,
    purge_one_terminal_payment,
    reconcile_one_expired_payment,
    retry_payment_event,
    verify_and_settle_crypto_invoice,
)
from ..config import get_settings
from ..crypto_pay import CryptoPayClient, CryptoPayError
from ..db import session_factory
from ..finance import FinanceError, claim_withdrawal, complete_withdrawal, retry_withdrawal
from ..metrics import BILLING_OPERATIONS, PAYMENT_EVENTS, WORKER_ACTIVE
from ..models import Owner, Payment, StarsRenewalCancellation
from ..owner_bot import interface_bot
from ..private_subscriptions import claim_private_notice, finish_private_notice

logger = logging.getLogger(__name__)


async def process_private_notice(worker_id: str) -> bool:
    async with session_factory() as session:
        claimed = await claim_private_notice(session, worker_id)
    if claimed is None:
        return False
    available = True
    if claimed.ends_at <= datetime.now(UTC):
        async with session_factory() as session:
            payments = list((await session.scalars(select(Payment).where(
                Payment.owner_id == claimed.owner_id, Payment.offer == "private_weekly",
                Payment.status == "created", Payment.created_at >= claimed.starts_at,
            ).order_by(Payment.id.desc()).limit(11))).all())
        settings = get_settings()
        client = (CryptoPayClient(settings.crypto_pay_api_token, settings.crypto_pay_api_base_url)
                  if settings.crypto_pay_api_token else None)
        available = client is not None and len(payments) <= 10
        for payment in payments[:10]:
            if client is None:
                break
            if not payment.provider_invoice_id:
                if payment.expires_at > datetime.now(UTC):
                    available = False
                continue
            try:
                invoice = await client.get_invoice(payment.provider_invoice_id)
                if invoice.status == "paid":
                    async with session_factory() as session:
                        await verify_and_settle_crypto_invoice(session, client, invoice.invoice_id, invoice=invoice)
                elif invoice.status not in {"active", "expired", "failed"}:
                    available = False
            except (CryptoPayError, FinanceError):
                available = False
    async with session_factory() as session:
        await finish_private_notice(session, claimed, worker_id, provider_available=available)
    BILLING_OPERATIONS.labels("private_notice", "checked" if available else "retry").inc()
    return True


async def process_stars_cancellation(worker_id: str) -> bool:
    now = datetime.now(UTC)
    async with session_factory() as session:
        row = await session.scalar(select(StarsRenewalCancellation).where(
            StarsRenewalCancellation.status.in_(("pending", "retry")),
            StarsRenewalCancellation.due_at <= now,
            or_(StarsRenewalCancellation.lease_expires_at.is_(None), StarsRenewalCancellation.lease_expires_at < now),
        ).order_by(StarsRenewalCancellation.due_at).with_for_update(skip_locked=True).limit(1))
        if row is None:
            return False
        owner = await session.get(Owner, row.owner_id)
        assert owner is not None
        telegram_id = owner.telegram_id
        row.attempts += 1
        attempt = row.attempts
        row.lease_owner = worker_id
        row.lease_expires_at = now + timedelta(seconds=60)
        await session.commit()
    error = ""
    try:
        await interface_bot().edit_user_star_subscription(user_id=telegram_id,
            telegram_payment_charge_id=row.charge_id, is_canceled=True)
    except TelegramAPIError as exc:
        error = type(exc).__name__
    async with session_factory() as session:
        current = await session.get(StarsRenewalCancellation, row.charge_id, with_for_update=True)
        if current is not None and current.lease_owner == worker_id and current.attempts == attempt:
            current.status = ("failed" if attempt >= 12 else "retry") if error else "sent"
            current.last_error = error
            current.due_at = datetime.now(UTC) + timedelta(seconds=min(900, 15 * 2**min(attempt, 6)))
            current.lease_owner = None
            current.lease_expires_at = None
            if error and attempt >= 12:
                from ..private_subscriptions import queue_notice
                await queue_notice(session, owner_id=current.owner_id, key=f"stars-cancel-failed:{current.charge_id}",
                    title="Проверьте автопродление Stars", body="Business оплачен, но Telegram не подтвердил отключение прежнего автопродления. Отключите его в Telegram или обратитесь в поддержку.")
            await session.commit()
    return True


async def process_one_payment_event(worker_id: str) -> bool:
    settings = get_settings()
    async with session_factory() as session:
        event = await claim_payment_event(session, worker_id=worker_id)
    if event is None:
        return False
    client = CryptoPayClient(settings.crypto_pay_api_token, settings.crypto_pay_api_base_url)
    try:
        invoice = await client.get_invoice(event.provider_reference)
        async with session_factory() as session:
            await verify_and_settle_crypto_invoice(
                session, client, event.provider_reference, invoice=invoice
            )
            await complete_payment_event(
                session, provider=event.provider, event_key=event.event_key
            )
    except (CryptoPayError, FinanceError) as exc:
        async with session_factory() as session:
            await retry_payment_event(
                session, event.id, worker_id=worker_id, error=type(exc).__name__
            )
        PAYMENT_EVENTS.labels("crypto_pay", "retry").inc()
    else:
        PAYMENT_EVENTS.labels("crypto_pay", "settled").inc()
    return True


async def process_one() -> bool:
    settings = get_settings()
    async with session_factory() as session:
        withdrawal = await claim_withdrawal(session)
    if withdrawal is None:
        return False
    client = CryptoPayClient(settings.crypto_pay_api_token, settings.crypto_pay_api_base_url)
    try:
        rate = await client.exchange_rate("USDT", "RUB")
        amount = (Decimal(withdrawal.requested_rub) / rate).quantize(
            Decimal("0.000001"), rounding=ROUND_DOWN
        )
        transfer = await client.transfer(
            user_id=withdrawal.recipient_telegram_id,
            amount=amount,
            spend_id=withdrawal.spend_id,
            comment="GramlyHello partner payout",
        )
        async with session_factory() as session:
            await complete_withdrawal(
                session,
                withdrawal.id,
                payout_amount=amount,
                exchange_rate_rub=rate,
                provider_transfer_id=str(transfer.get("transfer_id", "")),
            )
        BILLING_OPERATIONS.labels("withdrawal", "completed").inc()
    except (CryptoPayError, ArithmeticError, ValueError) as exc:
        logger.warning("Withdrawal retry id=%s", withdrawal.id, exc_info=True)
        try:
            reconciled_transfer = await client.get_transfer(withdrawal.spend_id)
        except CryptoPayError:
            reconciled_transfer = None
        if reconciled_transfer is not None and str(reconciled_transfer.get("status")) == "completed":
            amount = Decimal(str(reconciled_transfer["amount"]))
            rate = Decimal(withdrawal.requested_rub) / amount
            async with session_factory() as session:
                await complete_withdrawal(
                    session,
                    withdrawal.id,
                    payout_amount=amount,
                    exchange_rate_rub=rate,
                    provider_transfer_id=str(reconciled_transfer.get("transfer_id", "")),
                )
            BILLING_OPERATIONS.labels("withdrawal", "reconciled").inc()
        else:
            async with session_factory() as session:
                await retry_withdrawal(session, withdrawal.id, str(exc))
            BILLING_OPERATIONS.labels("withdrawal", "retry").inc()
    return True


async def process_one_reminder() -> bool:
    async with session_factory() as session:
        claimed = await claim_due_reminder(session)
    if claimed is None:
        return False
    reminder, telegram_id, bot_names = claimed
    error: str | None = None
    try:
        from ..private_subscriptions import queue_notice
        affected = ", ".join(bot_names) if bot_names else "подключённые боты"
        async with session_factory() as session:
            reminder_owner_id = await session.scalar(select(Owner.id).where(Owner.telegram_id == telegram_id))
            if reminder_owner_id is None:
                raise LookupError("Reminder owner unavailable")
            await queue_notice(session, owner_id=reminder_owner_id, key=f"subscription-reminder:{reminder.id}",
                title="Скоро продление Business",
                body=f"Оплаченный срок заканчивается через {reminder.days_before} дн.\n"
                     f"Боты: {affected}.\nПосле окончания доступ продолжится на Free: реклама вернётся, ротация приостановится.\n"
                     "Проверьте баланс и условия продления в разделе «Подписка».",
                ui={"emoji_key": "timer"})
            await session.commit()
    except Exception as exc:
        error = type(exc).__name__
    async with session_factory() as session:
        await finish_reminder(session, reminder.id, error=error)
    BILLING_OPERATIONS.labels("renewal_reminder", "retry" if error else "sent").inc()
    return True


async def process_one_expired_payment() -> bool:
    settings = get_settings()
    client = (
        CryptoPayClient(settings.crypto_pay_api_token, settings.crypto_pay_api_base_url)
        if settings.crypto_pay_api_token
        else None
    )
    async with session_factory() as session:
        result = await reconcile_one_expired_payment(session, client)
    if result is None:
        return False
    provider, outcome = result
    BILLING_OPERATIONS.labels(f"payment_expiry_{provider}", outcome).inc()
    return True


async def purge_one_expired_payment() -> bool:
    async with session_factory() as session:
        provider = await purge_one_terminal_payment(session)
    if provider is None:
        return False
    BILLING_OPERATIONS.labels(f"payment_cleanup_{provider}", "deleted").inc()
    return True


async def process_one_expired_subscription() -> bool:
    async with session_factory() as session:
        expired = await expire_one_business_subscription(session)
    if expired:
        BILLING_OPERATIONS.labels("subscription_expiry", "downgraded").inc()
    return expired


async def process_wallet() -> bool:
    from ..models import WalletOperation
    from ..wallet import activate, pay, process_renewal, reconcile_top_up
    settings = get_settings()
    async with session_factory() as session:
        op_id = await session.scalar(select(WalletOperation.id).where(
            WalletOperation.status == "succeeded", WalletOperation.activation == "pending"
        ).order_by(WalletOperation.created_at).limit(1))
        if op_id is not None:
            await activate(session, op_id)
            return True
        pending = await session.scalar(select(WalletOperation).where(
            WalletOperation.status == "pending", WalletOperation.kind == "subscription_charge",
            or_(WalletOperation.snapshot["renewal"].astext == "true",
                WalletOperation.expires_at <= datetime.now(UTC)),
        ).order_by(WalletOperation.created_at).limit(1))
        if pending is not None:
            await pay(session, pending.owner_id, pending.id)
            return True
        if not settings.crypto_pay_api_token:
            return False
        client = CryptoPayClient(settings.crypto_pay_api_token, settings.crypto_pay_api_base_url)
        try:
            renewed = await process_renewal(session, client)
            checked = await reconcile_top_up(session, client)
            return renewed or checked
        except (CryptoPayError, FinanceError) as exc:
            logger.warning("Wallet provider check unavailable class=%s", type(exc).__name__)
            return False


async def worker_loop() -> None:
    logging.basicConfig(level=logging.INFO)
    logger.info("Starting Gramly Welcome billing worker")
    worker_id = f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}"
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for event_signal in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(event_signal, stopping.set)
    import httpx
    from gramly_gateways.runtime import loop as gateway_loop

    from ..gateways import tick as gateway_tick
    gateway_client = httpx.AsyncClient(follow_redirects=False, limits=httpx.Limits(max_connections=2))
    async def gateway_work() -> bool:
        return await gateway_tick(session_factory, gateway_client)
    gateway_task = asyncio.create_task(gateway_loop(stopping, gateway_work))
    WORKER_ACTIVE.labels("billing").inc()
    try:
        while not stopping.is_set():
            payment_event = await process_one_payment_event(worker_id)
            private_notice = await process_private_notice(worker_id)
            canceled = await process_stars_cancellation(worker_id)
            handled = await process_one()
            reminded = await process_one_reminder()
            expired = await process_one_expired_payment()
            purged = await purge_one_expired_payment()
            wallet = await process_wallet()
            downgraded = await process_one_expired_subscription()
            if payment_event or private_notice or canceled or handled or reminded or expired or purged or wallet or downgraded:
                continue
            try:
                await asyncio.wait_for(stopping.wait(), timeout=1)
            except TimeoutError:
                pass
    finally:
        stopping.set()
        await gateway_task
        await gateway_client.aclose()
        WORKER_ACTIVE.labels("billing").dec()


def run() -> None:
    start_http_server(9090)
    asyncio.run(worker_loop())
