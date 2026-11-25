from __future__ import annotations

import hashlib
import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import cast

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .billing_offers import business_quote
from .crypto_pay import CryptoInvoice, CryptoPayClient, CryptoPayError
from .db import owner_transaction
from .finance import FinanceError, create_payment, settle_payment
from .models import (
    FeatureFlag,
    PrivateSubscription,
    Subscription,
    WalletAccount,
    WalletConsent,
    WalletEntry,
    WalletOperation,
    WalletRenewal,
)
from .private_subscriptions import private_manager, private_notices, queue_notice

CENT = Decimal("0.01")
MAX_AMOUNT = Decimal("9999999999999999.99")


def money(raw: str, *, top_up: bool = False) -> Decimal:
    if not re.fullmatch(r"[0-9]+(?:[.,][0-9]{1,2})?", raw.strip()):
        raise FinanceError("Введите сумму числом, не более двух знаков после запятой.")
    value = Decimal(raw.strip().replace(",", "."))
    if value <= 0 or value > MAX_AMOUNT or (top_up and value < 3):
        raise FinanceError("Минимальное пополнение — 3 USDT." if top_up and value < 3 else "Сумма вне технического диапазона USDT.")
    return value.quantize(CENT)


async def account(session: AsyncSession, owner_id: int) -> WalletAccount:
    await session.execute(insert(WalletAccount).values(owner_id=owner_id, balance=0).on_conflict_do_nothing())
    row = await session.get(WalletAccount, owner_id, with_for_update=True, populate_existing=True)
    assert row is not None
    return row


async def notice(session: AsyncSession, op: WalletOperation, event: str, body: str) -> None:
    if event == "created" or (event in {"insufficient", "unavailable"} and not op.snapshot.get("renewal")):
        return
    titles = {"paid": "Баланс пополнен", "active": "Подписка оплачена", "review": "Платёж на проверке",
              "expired": "Срок счёта истёк", "adjusted": "Баланс изменён"}
    await queue_notice(session, owner_id=op.owner_id, key=f"wallet:{op.id}:{event}",
        title=titles.get(event, "Баланс USDT"), body=f"{body}\nОперация: {op.id}",
        ui={"receipt_key": f"wallet:{op.id}", "event": event,
            "temporary": event not in {"paid", "active", "adjusted"},
            "emoji_key": "success" if event in {"paid", "active", "adjusted"} else "warning"})


async def incident(session: AsyncSession, op: WalletOperation, error: str) -> None:
    op.error = error[:128]
    # The permanent review row is the administrator's task even without Telegram recipients.
    flag = await session.get(FeatureFlag, "wallet_admin_notifications")
    for owner_id in (flag.config.get("owner_ids", []) if flag else []):
        if isinstance(owner_id, int):
            await queue_notice(session, owner_id=owner_id, key=f"wallet-review:{op.id}", title="Проверка платежа",
                body=f"Пользователь №{op.owner_id}, операция {op.id}, {op.amount:.2f} USDT. {error[:128]}")


def post(session: AsyncSession, wallet: WalletAccount, op: WalletOperation, *, actor: str = "", reason: str = "") -> None:
    after = wallet.balance + op.amount
    if after < 0:
        raise FinanceError("Недостаточно средств. Пополните баланс.")
    if after > MAX_AMOUNT:
        raise FinanceError("Баланс превышает технический диапазон USDT.")
    session.add(WalletEntry(operation_id=op.id, owner_id=op.owner_id, amount=op.amount,
        before_balance=wallet.balance, after_balance=after, actor=actor, reason=reason))
    wallet.balance = after
    op.status = "succeeded"


async def operation(session: AsyncSession, owner_id: int, key: str) -> WalletOperation | None:
    return cast(WalletOperation | None, await session.scalar(select(WalletOperation).where(WalletOperation.owner_id == owner_id,
        WalletOperation.idempotency_key == key).with_for_update().execution_options(populate_existing=True)))


async def create_top_up(session: AsyncSession, owner_id: int, raw: str, key: str, client: CryptoPayClient) -> WalletOperation:
    from .commercial import feature_flag_enabled
    value = money(raw, top_up=True)
    if not await feature_flag_enabled(session, "crypto_pay_bot_checkout"):
        raise FinanceError("Пополнение временно недоступно.")
    await account(session, owner_id)
    old = await operation(session, owner_id, key)
    if old:
        if old.kind != "top_up" or old.amount != value:
            raise FinanceError("Ключ платежа уже использован для другой суммы.")
        return old
    op = WalletOperation(owner_id=owner_id, idempotency_key=key, kind="top_up", amount=value,
        description="Пополнение USDT", expires_at=datetime.now(UTC) + timedelta(minutes=15))
    session.add(op)
    await session.flush()
    await session.commit()  # Pending intent survives an ambiguous provider timeout.
    try:
        invoice = await client.create_usdt_invoice(amount=value, payload=f"wallet:{owner_id}:{op.id}")
    except CryptoPayError:
        await account(session, owner_id)
        current_op = await session.get(WalletOperation, op.id, with_for_update=True, populate_existing=True)
        assert current_op is not None
        op = current_op
        await incident(session, op, "invoice_creation_unconfirmed")
        await session.commit()
        return op
    await account(session, owner_id)
    current_op = await session.get(WalletOperation, op.id, with_for_update=True, populate_existing=True)
    assert current_op is not None
    op = current_op
    if invoice.currency_type != "crypto" or invoice.raw.get("asset") != "USDT" or invoice.amount != value or invoice.payload != f"wallet:{owner_id}:{op.id}":
        await incident(session, op, "invoice_creation_mismatch")
        await session.commit()
        return op
    if op.invoice_id not in (None, invoice.invoice_id):
        raise FinanceError("Счёт не соответствует операции.")
    op.invoice_id, op.invoice_url = invoice.invoice_id, invoice.bot_invoice_url
    await notice(session, op, "created", f"Счёт на {value:.2f} USDT создан. Ожидаем оплату; срок — 15 минут.")
    await session.commit()
    return op


async def settle_top_up(session: AsyncSession, invoice: CryptoInvoice) -> WalletOperation:
    try:
        prefix, owner_raw, op_raw = invoice.payload.split(":")
        owner_id, op_id = int(owner_raw), uuid.UUID(op_raw)
    except (ValueError, AttributeError) as exc:
        raise FinanceError("Неизвестное пополнение.") from exc
    if prefix != "wallet":
        raise FinanceError("Неизвестное пополнение.")
    op = await session.get(WalletOperation, op_id)
    if op is None or op.owner_id != owner_id:
        raise FinanceError("Неизвестное пополнение.")
    wallet = await account(session, owner_id)
    op = await session.get(WalletOperation, op_id, with_for_update=True, populate_existing=True)
    if (op is None or op.owner_id != owner_id or op.kind != "top_up" or invoice.status != "paid"
        or invoice.currency_type != "crypto" or invoice.raw.get("asset") != "USDT"
        or invoice.amount != op.amount or op.invoice_id not in (None, invoice.invoice_id)
        or (invoice.paid_asset is not None and invoice.paid_asset != "USDT")):
        if op is not None:
            await incident(session, op, "invoice_verification_mismatch")
            await session.commit()
        raise FinanceError("Сумма, валюта или владелец счёта не совпадают.")
    if op.status == "succeeded":
        return op
    if op.status not in {"pending", "failed"}:
        raise FinanceError("Операция не подлежит зачислению.")
    op.invoice_id = invoice.invoice_id
    op.error = ""
    post(session, wallet, op)
    await notice(session, op, "paid", f"Пополнение +{op.amount:.2f} USDT. Баланс: {wallet.balance:.2f} USDT.")
    await session.commit()
    return op


async def quote(session: AsyncSession, owner_id: int, months: int, offer: str, key: str, client: CryptoPayClient, *, commit: bool = True) -> WalletOperation:
    from .billing import business_plan
    from .commercial import payment_method_ready
    if offer not in {"business", "private_weekly"} or (offer == "private_weekly" and months != 1):
        raise FinanceError("Неизвестная услуга.")
    await account(session, owner_id)
    old = await operation(session, owner_id, key)
    if old:
        if old.snapshot.get("offer") != offer or old.snapshot.get("months") != months:
            raise FinanceError("Ключ покупки уже использован.")
        return old
    plan = await business_plan(session)
    if not payment_method_ready(plan, "crypto_pay"):
        raise FinanceError("Стоимость подписки не настроена.")
    snapshot = business_quote(plan, months)
    if offer == "private_weekly":
        manager = await private_manager(session)
        if manager is None:
            raise FinanceError("Business+ временно недоступен.")
        usd_rate = await client.exchange_rate("USDT", "USD")
        if not usd_rate.is_finite() or usd_rate <= 0:
            raise FinanceError("Курс временно недоступен.")
        value = (Decimal("15") / usd_rate).quantize(CENT, ROUND_HALF_UP)
        rate = await client.exchange_rate("USDT", "RUB")
        snapshot.update(manager_owner_id=manager, period_days=7, usd_rub_rate=str(rate / usd_rate), fiat="USD", amount="15.00")
    else:
        rate = await client.exchange_rate("USDT", "RUB")
        value = (Decimal(str(snapshot["rub"])) / rate).quantize(CENT, ROUND_HALF_UP) if rate.is_finite() and rate > 0 else Decimal(0)
    if not rate.is_finite() or rate <= 0 or value <= 0 or value > MAX_AMOUNT:
        raise FinanceError("Курс или сумма временно недоступны.")
    snapshot.update(offer=offer, months=months, plan_id=plan.id, rate=str(rate), rub=str((value * rate).quantize(CENT)), surface="wallet")
    op = WalletOperation(owner_id=owner_id, idempotency_key=key, kind="subscription_charge", amount=-value,
        description=f"{'Business+' if offer == 'private_weekly' else 'Business'} · {snapshot['period_days']} дней",
        snapshot=snapshot, expires_at=datetime.now(UTC) + timedelta(minutes=15))
    session.add(op)
    await session.flush()
    if commit:
        await session.commit()
    return op


async def pay(session: AsyncSession, owner_id: int, op_id: uuid.UUID) -> WalletOperation:
    from .models import Plan
    wallet = await account(session, owner_id)
    op = await session.get(WalletOperation, op_id, with_for_update=True, populate_existing=True)
    if op is None or op.owner_id != owner_id or op.kind != "subscription_charge":
        raise FinanceError("Покупка не найдена.")
    if op.status != "pending":
        if op.status == "succeeded" and op.activation == "pending":
            await session.commit()
            return await activate(session, op.id)
        return op
    renewal = await session.get(WalletRenewal, (owner_id, str(op.snapshot.get("offer"))), with_for_update=True) if op.snapshot.get("renewal") else None
    if op.snapshot.get("renewal") and (renewal is None or not renewal.enabled or datetime.now(UTC) >= renewal.deadline or op.snapshot.get("period_end") != renewal.period_end.isoformat()):
        op.status, op.error = "failed", "renewal_canceled"
    elif op.expires_at is None or op.expires_at <= datetime.now(UTC):
        op.status, op.error = "failed", "quote_expired"
    elif wallet.balance < -op.amount:
        op.status, op.error = "failed", "insufficient_funds"
        await notice(session, op, "insufficient", "Недостаточно средств для оплаты. Пополните баланс.")
    else:
        snap = op.snapshot
        plan = await session.get(Plan, int(snap["plan_id"]))
        if plan is None or not plan.is_active:
            op.status, op.error = "failed", "plan_unavailable"
            await notice(session, op, "unavailable", "Не удалось оплатить: подписка временно недоступна. Списания не было.")
        else:
            payment = await create_payment(session, owner_id=owner_id, plan=plan, provider="wallet",
                amount_rub=Decimal(snap["rub"]), original_amount=-op.amount, original_currency="USDT",
                period_days=int(snap["period_days"]), offer=str(snap["offer"]), purchase_snapshot=snap)
            op.payment_id = payment.id
            post(session, wallet, op)
            op.activation = "pending"
    await session.commit()
    if op.activation == "pending":
        return await activate(session, op.id)
    return op


async def activate(session: AsyncSession, op_id: uuid.UUID) -> WalletOperation:
    from .models import Payment
    # The debit is already durable. A failed grant becomes a review task, never a new debit.
    op = await session.get(WalletOperation, op_id)
    if op is None:
        raise FinanceError("Операция не найдена.")
    await account(session, op.owner_id)
    op = await session.get(WalletOperation, op_id, with_for_update=True, populate_existing=True)
    assert op is not None
    if op.status != "succeeded" or op.activation != "pending":
        return op
    try:
        async with session.begin_nested():
            token = owner_transaction.set(session)
            try:
                payment = await session.get(Payment, op.payment_id)
                assert payment is not None
                # A delayed worker recovery must not expire an already accepted wallet payment.
                payment.expires_at = max(payment.expires_at, datetime.now(UTC))
                await settle_payment(session, payment_id=payment.id, provider_invoice_id=f"wallet:{op.id}",
                    paid_at=datetime.now(UTC), original_amount=-op.amount, original_currency="USDT",
                    paid_asset="USDT", exchange_rate_rub=Decimal(op.snapshot["rate"]))
                offer = str(op.snapshot["offer"])
                subscription: PrivateSubscription | Subscription | None
                if offer == "private_weekly":
                    subscription = await session.get(PrivateSubscription, op.owner_id)
                else:
                    subscription = await session.scalar(select(Subscription).where(Subscription.owner_id == op.owner_id))
                assert subscription is not None and subscription.ends_at is not None
                renewal = await session.get(WalletRenewal, (op.owner_id, offer), with_for_update=True)
                if renewal is None:
                    renewal = WalletRenewal(owner_id=op.owner_id, offer=offer, months=int(op.snapshot["months"]))
                    session.add(renewal)
                # Manual purchase is explicit consent; automatic renewal preserves the current setting.
                if not op.snapshot.get("renewal"):
                    renewal.enabled = True
                    session.add(WalletConsent(owner_id=op.owner_id, offer=offer, enabled=True, source=f"purchase:{op.id}"))
                renewal.period_end = subscription.ends_at
                renewal.deadline = subscription.ends_at + timedelta(hours=72)
                renewal.next_attempt = subscription.ends_at if renewal.enabled else None
                renewal.months, renewal.attempts, renewal.last_state = int(op.snapshot["months"]), 0, "scheduled"
                if isinstance(subscription, Subscription):
                    subscription.auto_renew = renewal.enabled
                op.activation = "active"
                await notice(session, op, "active", f"{op.description}.\nСписано: {-op.amount:.2f} USDT.\nДоступ до {subscription.ends_at:%d.%m.%Y %H:%M} UTC.\nАвтопродление: {'включено' if renewal.enabled else 'выключено'}.")
                await session.flush()
            finally:
                owner_transaction.reset(token)
    except Exception as exc:
        # Do not expose provider text, credentials or database parameters.
        op = await session.get(WalletOperation, op_id, populate_existing=True)
        assert op is not None
        op.activation = "review"
        renewal = await session.get(WalletRenewal, (op.owner_id, str(op.snapshot["offer"])), with_for_update=True)
        if renewal is not None:
            renewal.next_attempt, renewal.last_state = None, "activation_review"
        await incident(session, op, f"activation:{type(exc).__name__}")
        await notice(session, op, "review", "Платёж принят и передан администрации на проверку. Повторное списание не требуется.")
    await session.commit()
    return op


async def toggle_renewal(session: AsyncSession, owner_id: int, offer: str, enabled: bool, source: str, *, commit: bool = True) -> WalletRenewal:
    await account(session, owner_id)
    row = await session.get(WalletRenewal, (owner_id, offer), with_for_update=True, populate_existing=True)
    if row is None:
        raise FinanceError("Подписка с баланса не найдена.")
    source = source if len(source) <= 96 else source[:24] + ":" + hashlib.sha256(source.encode()).hexdigest()
    previous = await session.scalar(select(WalletConsent).where(WalletConsent.owner_id == owner_id, WalletConsent.source == source))
    if previous is not None:
        if previous.offer != offer or previous.enabled != enabled:
            raise FinanceError("Ключ настройки автопродления уже использован.")
        return row
    session.add(WalletConsent(owner_id=owner_id, offer=offer, enabled=enabled, source=source))
    if row.enabled != enabled:
        row.enabled = enabled
        now = datetime.now(UTC)
        row.next_attempt = max(now, row.period_end) if enabled and now < row.deadline and row.last_state != "activation_review" else None
        await session.flush()
        private = await session.get(PrivateSubscription, owner_id, with_for_update=True) if offer == "private_weekly" else None
        if private is not None:
            private.renewal_enabled = enabled
            private.revision += 1
            private.notice_due_at = max(now, private.ends_at - timedelta(days=1)) if enabled else None
            private.lease_owner = private.lease_expires_at = None
            await private_notices(session, private, "resumed" if enabled else "canceled", f"wallet-toggle:{source}")
        else:
            await queue_notice(session, owner_id=owner_id, key=f"wallet-toggle:{source}", title="Автопродление",
                body=f"Автопродление {'включено' if enabled else 'выключено'}. Оплаченный срок сохраняется. После границы 72 часа нужна новая покупка.")
    if commit:
        await session.commit()
    return row


async def adjust(session: AsyncSession, owner_id: int, amount: Decimal, key: str, actor: str, reason: str,
                 *, kind: str = "admin_adjustment", original_id: uuid.UUID | None = None) -> WalletOperation:
    if not actor or not reason.strip() or len(reason.strip()) > 500 or kind not in {"admin_adjustment", "refund", "reversal"}:
        raise FinanceError("Укажите администратора и причину (до 500 символов).")
    if not amount.is_finite() or amount == 0 or abs(amount) > MAX_AMOUNT or amount != amount.quantize(CENT):
        raise FinanceError("Некорректная сумма корректировки.")
    wallet = await account(session, owner_id)
    old = await operation(session, owner_id, key)
    if old:
        if old.amount != amount or old.kind != kind or old.snapshot.get("actor") != actor or old.snapshot.get("reason") != reason.strip() or old.snapshot.get("original_id") != (str(original_id) if original_id else None):
            raise FinanceError("Ключ корректировки уже использован.")
        return old
    if kind in {"refund", "reversal"}:
        original = await session.get(WalletOperation, original_id)
        if original is None or original.owner_id != owner_id or original.status != "succeeded" or amount != -original.amount:
            raise FinanceError("Возврат не соответствует исходной операции.")
        prior = await session.scalar(select(WalletOperation.id).where(WalletOperation.owner_id == owner_id,
            WalletOperation.kind.in_(["refund", "reversal"]), WalletOperation.snapshot["original_id"].astext == str(original_id)))
        if prior:
            raise FinanceError("Компенсация уже выполнена.")
    op = WalletOperation(owner_id=owner_id, idempotency_key=key, kind=kind, amount=amount, description=reason.strip()[:255],
        snapshot={"actor": actor, "reason": reason.strip(), "original_id": str(original_id) if original_id else None})
    session.add(op)
    await session.flush()
    post(session, wallet, op, actor=actor, reason=reason.strip())
    if kind in {"refund", "reversal"} and original_id is not None:
        original = await session.get(WalletOperation, original_id)
        assert original is not None
        if original.payment_id is not None:
            from .finance import refund_payment
            from .models import Payment
            payment = await session.get(Payment, original.payment_id, with_for_update=True)
            assert payment is not None
            if payment.status == "paid":
                token = owner_transaction.set(session)
                try:
                    await refund_payment(session, payment.id, reason=reason.strip())
                finally:
                    owner_transaction.reset(token)
            elif payment.status in {"created", "expired"}:
                payment.status = "failed"
            original.activation = "compensated"
            renewal = await session.get(WalletRenewal, (owner_id, str(original.snapshot["offer"])))
            if renewal is not None:
                await toggle_renewal(session, owner_id, renewal.offer, False, f"compensation:{op.id}", commit=False)
    await notice(session, op, "adjusted", f"Корректировка {amount:+.2f} USDT. Баланс: {wallet.balance:.2f} USDT. {reason.strip()}")
    await session.commit()
    return op


async def history(session: AsyncSession, owner_id: int, filter_by: str = "all", page: int = 0) -> list[WalletOperation]:
    if filter_by not in {"all", "topups", "charges"} or page < 0:
        raise FinanceError("Некорректный фильтр истории.")
    query = select(WalletOperation).where(WalletOperation.owner_id == owner_id)
    if filter_by == "topups":
        query = query.where(WalletOperation.kind == "top_up")
    elif filter_by == "charges":
        query = query.where(WalletOperation.kind.in_(["subscription_charge", "service_charge"]))
    return list((await session.scalars(query.order_by(WalletOperation.created_at.desc(), WalletOperation.id.desc()).offset(page * 10).limit(11))).all())


async def reconcile_top_up(session: AsyncSession, client: CryptoPayClient) -> bool:
    now = datetime.now(UTC)
    op = await session.scalar(select(WalletOperation).where(WalletOperation.kind == "top_up",
        WalletOperation.status == "pending", WalletOperation.snapshot["gateway"].astext.is_(None), or_(WalletOperation.checked_at.is_(None), WalletOperation.checked_at < now - timedelta(minutes=1)))
        .order_by(WalletOperation.created_at).with_for_update(skip_locked=True).limit(1))
    if op is None:
        return False
    op_id, invoice_id = op.id, op.invoice_id
    op.checked_at = now
    await session.commit()
    if invoice_id is None:
        return True  # Ambiguous creation stays reviewable; a signed paid event can recover it.
    invoice = await client.get_invoice(invoice_id)
    if invoice.invoice_id != invoice_id:
        raise FinanceError("Invoice reference mismatch")
    if invoice.status == "paid":
        await settle_top_up(session, invoice)
    elif invoice.status in {"expired", "failed"}:
        op = await session.get(WalletOperation, op_id, with_for_update=True, populate_existing=True)
        if op and op.status == "pending":
            op.status, op.error = "failed", "invoice_expired"
            await notice(session, op, "expired", "Счёт на пополнение истёк. Средства не зачислены.")
            await session.commit()
    return True


async def process_renewal(session: AsyncSession, client: CryptoPayClient, *, now: datetime | None = None) -> bool:
    now = now or datetime.now(UTC)
    # Account first is the shared lock order used by toggles, purchases and settlement.
    owner_id = await session.scalar(select(WalletRenewal.owner_id).where(WalletRenewal.enabled.is_(True),
        WalletRenewal.next_attempt <= now).order_by(WalletRenewal.next_attempt).limit(1))
    if owner_id is None:
        return False
    await account(session, owner_id)
    row = await session.scalar(select(WalletRenewal).where(WalletRenewal.owner_id == owner_id,
        WalletRenewal.enabled.is_(True), WalletRenewal.next_attempt <= now).with_for_update().execution_options(populate_existing=True).limit(1))
    if row is None:
        return False
    current = await session.get(PrivateSubscription, owner_id) if row.offer == "private_weekly" else await session.scalar(select(Subscription).where(Subscription.owner_id == owner_id))
    if current is not None and current.ends_at is not None and current.ends_at != row.period_end:
        row.enabled, row.next_attempt, row.last_state = False, None, "replaced"
        session.add(WalletConsent(owner_id=owner_id, offer=row.offer, enabled=False, source="subscription-replaced"))
        await session.commit()
        return True
    if now >= row.deadline:
        row.next_attempt, row.last_state = None, "window_ended"
        await queue_notice(session, owner_id=owner_id, key=f"wallet-window:{row.offer}:{row.period_end.isoformat()}",
            title="Автопродление", body="Окно повторов 72 часа завершилось. Для продолжения нужна новая покупка подписки.")
        await session.commit()
        return True
    # One intent per original period/hour; pay serializes the debit and rechecks consent.
    offer = row.offer
    key = f"renew:{offer}:{int(row.period_end.timestamp())}:{row.attempts}"
    try:
        op = await quote(session, owner_id, row.months, row.offer, key, client, commit=False)
        await account(session, owner_id)
        row = await session.get(WalletRenewal, (owner_id, offer), with_for_update=True, populate_existing=True)
        assert row is not None
        # Disabling during provider lookup wins; the expired quote creates no debit.
        if not row.enabled or datetime.now(UTC) >= row.deadline:
            await session.commit()
            return True
        op.snapshot = {**op.snapshot, "renewal": True, "period_end": row.period_end.isoformat()}
        row.attempts += 1
        row.next_attempt = min(now + timedelta(hours=1), row.deadline)
        row.last_state = "attempted"
        await session.commit()
        # pay rechecks the renewal switch under the same account lock.
        await pay(session, owner_id, op.id)
    except (FinanceError, CryptoPayError, ArithmeticError):
        await account(session, owner_id)
        row = await session.get(WalletRenewal, (owner_id, offer), with_for_update=True, populate_existing=True)
        assert row is not None
        row.attempts += 1
        row.next_attempt = min(now + timedelta(hours=1), row.deadline) if row.enabled else None
        row.last_state = "failed"
        await queue_notice(session, owner_id=owner_id, key=f"wallet-renew-failed:{key}", title="Автопродление",
            body="Не удалось продлить подписку. Повторим через час в пределах 72 часов; автопродление можно отключить.")
        await session.commit()
    return True
