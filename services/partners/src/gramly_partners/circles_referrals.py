"""Exact USDT referral ledger. No provider IO runs in a purchase transaction."""
import hashlib
import re
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from html import escape
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from .circles_models import Customer
from .circles_referral_models import ReferralEntry, ReferralPayout, ReferralRate, ReferralSale, ReferralWallet
from .circles_ui import markup, payment_message
from .models import utcnow

MICRO = 1_000_000
ACTIVE = ("requested", "processing", "review")
NEVER = datetime(9999, 1, 1, tzinfo=UTC)


def micro(value, *, zero=False):
    try:
        amount = Decimal(str(value).replace(",", "."))
        if not amount.is_finite() or amount < 0 or not zero and amount == 0 or amount > 1_000_000_000:
            raise ValueError
        exact = amount * MICRO
        if exact != exact.to_integral_value():
            raise ValueError
        return int(exact)
    except (ValueError, InvalidOperation):
        raise HTTPException(422, "Введите сумму USDT, до шести знаков после запятой") from None


def money(value):
    return format(Decimal(value) / MICRO, ".6f").rstrip("0").rstrip(".") or "0"


def address_valid(value):
    if not isinstance(value, str) or not re.fullmatch(r"T[1-9A-HJ-NP-Za-km-z]{33}", value):
        return False
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    number = 0
    for char in value:
        number = number * 58 + alphabet.index(char)
    try:
        raw = number.to_bytes(25, "big")
    except OverflowError:
        return False
    return raw[0] == 0x41 and hashlib.sha256(hashlib.sha256(raw[:21]).digest()).digest()[:4] == raw[21:]


async def wallet(session, customer_id):
    row = await session.get(ReferralWallet, customer_id, with_for_update=True, populate_existing=True)
    if row is not None:
        return row
    await session.execute(insert(ReferralWallet).values(customer_id=customer_id, pending=0, balance=0,
        reserved=0, paid=0, revision=1).on_conflict_do_nothing())
    return await session.get(ReferralWallet, customer_id, with_for_update=True, populate_existing=True)


def wallet_json(row):
    return {"pending": money(row.pending), "available": money(max(0, row.balance - row.reserved)),
        "reserved": money(row.reserved), "paid": money(row.paid), "debt": money(max(0, -row.balance)),
        "earned": money(row.pending + row.balance + row.paid), "revision": row.revision}


async def entry(session, *, key, is_test, kind, owner=None, order=None, payout=None,
                pending=0, balance=0, reserved=0, paid=0, metrics=None, actor="", customer_id=None):
    if await session.scalar(select(ReferralEntry.id).where(ReferralEntry.key == key)):
        return False
    liability_before = owner.pending + max(0, owner.balance) if owner else 0
    debt_before = max(0, -owner.balance) if owner else 0
    if owner is not None:
        owner.pending += pending
        owner.balance += balance
        owner.reserved += reserved
        owner.paid += paid
        owner.revision += 1
    values = dict(metrics or {})
    if owner:
        values["liability"] = owner.pending + max(0, owner.balance) - liability_before
        values["debt"] = max(0, -owner.balance) - debt_before
    for name, value in (("pending", pending), ("balance", balance), ("reserved", reserved), ("paid", paid)):
        values[name] = value
    row = ReferralEntry(key=key, is_test=is_test, kind=kind, customer_id=owner.customer_id if owner else customer_id,
        order_id=order, payout_id=payout, pending_delta=pending, balance_delta=balance,
        reserved_delta=reserved, paid_delta=paid, metrics=values, actor=actor)
    session.add(row)
    await session.flush()
    from .circles_analytics_models import AnalyticsFinanceChange
    session.add(AnalyticsFinanceChange(kind="referral", source=str(row.id)))
    return True


async def obligation(session, settings, user, order, paid_at):
    started = settings.circles_referrals_started_at
    if (not settings.circles_referrals_enabled or started is None or started.tzinfo is None
            or paid_at < started or user.is_test != order.is_test):
        return
    inviter = None
    if user.inviter_id and user.inviter_id != user.id:
        inviter = await session.scalar(select(Customer.id).where(Customer.id == user.inviter_id,
            Customer.telegram_id != user.telegram_id, Customer.is_test == user.is_test))
    currency = "XTR" if order.provider == "telegram_stars" else order.gateway_currency if order.provider == "hosted" else "USD"
    amount = order.stars_amount if currency == "XTR" else order.gateway_amount if order.provider == "hosted" else order.price_cents
    await session.execute(insert(ReferralSale).values(order_id=order.id, customer_id=user.id,
        inviter_id=inviter, is_test=user.is_test, provider=order.provider, currency=currency, base_amount=amount,
        stars_rate=str(settings.circles_referral_stars_usd_rate), policy_version="80-20-v2:" + str(settings.circles_referral_stars_usd_rate),
        paid_at=paid_at, hold_until=paid_at + timedelta(days=21 if currency == "XTR" else 7),
        due_at=utcnow(), stage="valuation", refunded_amount=0, applied_refund=0).on_conflict_do_nothing())


async def refund(session, order_id, *, cumulative_amount=None):
    from .circles_promotions import refund as promotion_refund
    await promotion_refund(session, order_id)
    sale = await session.get(ReferralSale, order_id, with_for_update=True)
    if sale:
        amount = sale.base_amount if cumulative_amount is None else cumulative_amount
        if type(amount) is not int or not 0 <= amount <= sale.base_amount:
            raise ValueError("referral_refund_amount_invalid")
        sale.refunded_amount = max(sale.refunded_amount, amount)
        sale.due_at = utcnow()


async def fresh_rate(session, is_test, now=None):
    now = now or utcnow()
    row = await session.get(ReferralRate, is_test)
    if row is None or not timedelta(0) <= now - row.source_at <= timedelta(minutes=5):
        return None
    try:
        valid = all(Decimal(row.values.get(k, "0")).is_finite() and Decimal(row.values.get(k, "0")) > 0 for k in ("RUB", "USD"))
    except (InvalidOperation, TypeError, ValueError):
        valid = False
    if not valid:
        return None
    return {**row.values, "source_at": row.source_at.isoformat(), "source": "CryptoPay:getExchangeRates"}


def share_percent(sale):
    return {"65-35-v1": 65, "80-20-v2": 80}[sale.policy_version.split(":", 1)[0]]


def value_micro(sale, rates):
    base = Decimal(sale.base_amount)
    usd = base * Decimal(sale.stars_rate) if sale.currency == "XTR" else base / 100
    units = usd / Decimal(rates["USD"] if sale.currency == "XTR" else rates[sale.currency])
    return int((units * MICRO).to_integral_value(rounding=ROUND_DOWN))


def notify(session, settings, keyring, user, title, detail):
    if user.is_test != (settings.payment_environment == "test"):
        return
    from .interface_transport import payment_notice
    payment_notice(session, settings, keyring, user, {"chat_id": user.telegram_id,
        **payment_message(title, detail), "reply_markup": markup([[("Реферальная программа", "referrals", "invite", None)]])})


async def settle_one(session, settings, keyring, now=None):
    now = now or utcnow()
    sale = await session.scalar(select(ReferralSale).where(ReferralSale.due_at <= now,
        ReferralSale.is_test == (settings.payment_environment == "test"))
        .order_by(ReferralSale.due_at, ReferralSale.order_id).limit(1).with_for_update(skip_locked=True))
    if sale is None:
        return False
    credited = False
    owner = await wallet(session, sale.inviter_id) if sale.inviter_id else None
    if sale.stage == "valuation":
        rates = await fresh_rate(session, sale.is_test, now)
        if rates is None:
            sale.due_at = now + timedelta(minutes=1)
            return True
        sale.valuation = {**rates, "valued_at": now.isoformat(), "stars_usd_rate": sale.stars_rate}
        sale.base_micro = value_micro(sale, rates)
        sale.commission_micro = sale.base_micro * share_percent(sale) // 100 if owner else 0
        fee_micro = None
        if sale.provider == "hosted":
            from .gateway_models import GatewayCheckout
            checkout = await session.scalar(select(GatewayCheckout).where(GatewayCheckout.target_kind == "circles",
                GatewayCheckout.target_id == sale.order_id).limit(1))
            if checkout and checkout.merchant_amount is not None and checkout.merchant_currency == sale.currency:
                fee_micro = int((Decimal(max(0, sale.base_amount - checkout.merchant_amount)) / 100
                    / Decimal(rates[sale.currency]) * MICRO).to_integral_value(rounding=ROUND_DOWN))
                sale.valuation = {**sale.valuation, "merchant_amount": checkout.merchant_amount,
                    "merchant_currency": checkout.merchant_currency, "charged_amount": checkout.charged_amount}
        previous = await session.scalar(select(ReferralSale.order_id).where(
            ReferralSale.customer_id == sale.customer_id, ReferralSale.inviter_id == sale.inviter_id,
            ReferralSale.stage != "valuation", ReferralSale.order_id != sale.order_id).limit(1)) if owner else None
        credited = await entry(session, key=f"sale:{sale.order_id}:credit", is_test=sale.is_test, kind="commission",
            owner=owner, order=sale.order_id, pending=sale.commission_micro,
            metrics={"sales": 1, "referred_sales": int(owner is not None), "first_payers": int(owner is not None and not previous),
                "repeat_payments": int(owner is not None and bool(previous)),
                "base_micro": sale.base_micro, "commission_micro": sale.commission_micro,
                "gramly_micro": sale.base_micro - sale.commission_micro,
                "nominal_" + sale.currency: sale.base_amount, "fees_unknown": int(fee_micro is None),
                "merchant_fee_micro": fee_micro or 0, "valuations": 1})
        sale.stage = "held"
    if sale.refunded_amount > sale.applied_refund:
        before = sale.commission_micro * sale.applied_refund // sale.base_amount
        after = sale.commission_micro * sale.refunded_amount // sale.base_amount
        base_before = sale.base_micro * sale.applied_refund // sale.base_amount
        base_after = sale.base_micro * sale.refunded_amount // sale.base_amount
        amount = after - before
        await entry(session, key=f"sale:{sale.order_id}:refund:{sale.refunded_amount}", is_test=sale.is_test,
            kind="refund", owner=owner, order=sale.order_id,
            pending=-amount if sale.stage == "held" else 0, balance=-amount if sale.stage == "released" else 0,
            metrics={"refund_micro": base_after - base_before, "commission_micro": -amount,
                "gramly_micro": -(base_after - base_before - amount),
                "nominal_" + sale.currency: -(sale.refunded_amount - sale.applied_refund)})
        sale.applied_refund = sale.refunded_amount
        if owner and owner.balance < owner.reserved:
            payout = await session.scalar(select(ReferralPayout).where(ReferralPayout.customer_id == owner.customer_id,
                ReferralPayout.status.in_(ACTIVE)).with_for_update())
            if payout:
                if payout.status == "requested":
                    await entry(session, key=f"payout:{payout.id}:cancel", is_test=sale.is_test, kind="cancelled",
                        owner=owner, payout=payout.id, reserved=-payout.amount_micro, metrics={"cancelled": 1})
                    payout.status, payout.reason = "cancelled", "Корректировка после возврата покупки"
                else:
                    payout.status, payout.reason = "review", "Возврат покупки; проверить перевод и обязательства"
                payout.revision += 1
                user = await session.get(Customer, owner.customer_id)
                notify(session, settings, keyring, user, "Заявка на вывод обновлена", escape(payout.reason))
    if sale.stage == "held" and sale.hold_until <= now:
        amount = sale.commission_micro - sale.commission_micro * sale.refunded_amount // sale.base_amount
        await entry(session, key=f"sale:{sale.order_id}:release", is_test=sale.is_test, kind="available",
            owner=owner, order=sale.order_id, pending=-amount, balance=amount)
        sale.stage = "released"
    if credited and owner:
        earned = sale.commission_micro - sale.commission_micro * sale.refunded_amount // sale.base_amount
        if earned > 0:
            user = await session.get(Customer, owner.customer_id)
            native = str(sale.base_amount) if sale.currency == "XTR" else format(Decimal(sale.base_amount) / 100, ".2f")
            available = (f"Доступно с <b>{sale.hold_until.astimezone(ZoneInfo('Europe/Moscow')):%d.%m.%Y %H:%M} МСК</b>."
                if sale.stage == "held" else "Срок ожидания завершён; заработок учтён в балансе.")
            correction = " Возврат части оплаты уже учтён." if sale.refunded_amount else ""
            notify(session, settings, keyring, user, "Реферал оплатил покупку",
                f"Оплата: <b>{native} {'Stars' if sale.currency == 'XTR' else sale.currency}</b>.\n"
                f"Ваш заработок · {share_percent(sale)}%: <b>{money(earned)} USDT</b>.{correction}\n\n{available}\n"
                "<blockquote>При возврате покупки заработок корректируется. Подробности — в реферальном разделе.</blockquote>")
    sale.due_at = sale.hold_until if sale.stage == "held" else NEVER
    return True


async def tick(sessions, settings, keyring, crypto, *, refresh=False):
    if not settings.circles_enabled:
        return
    from .payments import provider_ready
    if refresh and provider_ready(settings, "crypto_pay"):
        # Provider IO is outside transactions; exactly one getExchangeRates request per refresh.
        values = await crypto.call("getExchangeRates")
        rates = {}
        for row in values if isinstance(values, list) else []:
            if isinstance(row, dict) and row.get("source") == "USDT" and row.get("target") in {"RUB", "USD"} and row.get("is_valid") is not False:
                try:
                    rate = Decimal(str(row.get("rate")))
                    if rate.is_finite() and rate > 0:
                        rates[row["target"]] = str(rate)
                except InvalidOperation:
                    pass
        if len(rates) == 2:
            async with sessions() as session, session.begin():
                at = utcnow()
                await session.execute(insert(ReferralRate).values(is_test=settings.payment_environment == "test", values=rates, source_at=at)
                    .on_conflict_do_update(index_elements=[ReferralRate.is_test], set_={"values": rates, "source_at": at}))
    async with sessions() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout='500ms'"))
        await session.execute(text("SET LOCAL lock_timeout='50ms'"))
        for _ in range(20):
            if not await settle_one(session, settings, keyring):
                break


async def request_payout(session, settings, keyring, user, amount_micro, address, token, revision):
    if user.is_test != (settings.payment_environment == "test"):
        raise HTTPException(409, "Окружение заявки не совпадает с ботом")
    if not settings.circles_referrals_started_at or not settings.circles_referral_admin_id:
        raise HTTPException(409, "Вывод временно недоступен")
    if not address_valid(address):
        raise HTTPException(422, "Проверьте адрес USDT в сети TRC20")
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        raise HTTPException(422, "Подтверждение недействительно")
    owner = await wallet(session, user.id)
    previous = await session.get(ReferralPayout, token)
    if previous:
        if (previous.customer_id != user.id or previous.amount_micro != amount_micro
                or keyring.decrypt(previous.address_ciphertext) != address):
            raise HTTPException(409, "Подтверждение недействительно")
        return previous
    if owner.revision != revision:
        raise HTTPException(409, "Баланс изменился. Проверьте сумму и подтвердите снова")
    rates = await fresh_rate(session, user.is_test)
    if rates is None:
        raise HTTPException(409, "Курс временно недоступен. Баланс сохранён; повторите позже")
    if type(amount_micro) is not int or amount_micro <= 0 or amount_micro > owner.balance - owner.reserved:
        raise HTTPException(409, "Недостаточно доступного заработка")
    if Decimal(amount_micro) / MICRO * Decimal(rates["RUB"]) < 1500:
        raise HTTPException(422, "Минимальная сумма вывода — эквивалент 1500 ₽")
    if await session.scalar(select(ReferralPayout.id).where(ReferralPayout.customer_id == user.id, ReferralPayout.status.in_(ACTIVE)).limit(1)):
        raise HTTPException(409, "У вас уже есть активная заявка на вывод")
    payout = ReferralPayout(id=token, customer_id=user.id, is_test=user.is_test, amount_micro=amount_micro,
        address_ciphertext=keyring.encrypt(address), quote=rates, status="requested")
    session.add(payout)
    await session.flush()
    await entry(session, key=f"payout:{token}:request", is_test=user.is_test, kind="requested", owner=owner,
        payout=token, reserved=amount_micro, metrics={"requested": 1})
    notify(session, settings, keyring, user, "Заявка на вывод принята",
        f"Сумма: <b>{money(amount_micro)} USDT</b>\nСеть: <b>TRC20</b>\nКомиссию сети оплачивает Gramly.")
    from .payments import enqueue
    enqueue(session, keyring, None, settings.circles_referral_admin_id, "sendMessage", {
        "chat_id": settings.circles_referral_admin_id, **payment_message("Заявка на вывод",
            f"<code>{token}</code>\n<b>{money(amount_micro)} USDT · TRC20</b>\nАдрес: <code>{address}</code>"),
        "reply_markup": markup([[("Взять в работу", f"refadmin:t:{token}:1")],
                                  [("Отклонить", f"refadmin:r:{token}:1")]])})
    return payout


async def payout_action(session, settings, keyring, ident, action, revision, *, actor, reason="", tx_hash=None, fee_micro=0):
    row = await session.get(ReferralPayout, ident)
    if row is None:
        raise HTTPException(404, "Заявка не найдена")
    owner = await wallet(session, row.customer_id)
    row = await session.get(ReferralPayout, ident, with_for_update=True, populate_existing=True)
    if row.revision != revision:
        raise HTTPException(409, "Заявка изменилась. Откройте её заново")
    if action == "take" and row.status == "requested":
        if owner.balance < owner.reserved:
            raise HTTPException(409, "Баланс изменился; требуется сверка")
        row.status = "processing"
    elif action == "reject" and row.status == "requested" and len(reason.strip()) >= 3:
        row.status, row.reason = "rejected", reason.strip()[:512]
        await entry(session, key=f"payout:{ident}:reject", is_test=row.is_test, kind="rejected", owner=owner,
            payout=ident, reserved=-row.amount_micro, actor=actor, metrics={"rejected": 1})
    elif action == "paid" and row.status in {"processing", "review"}:
        if not isinstance(tx_hash, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", tx_hash) or type(fee_micro) is not int or fee_micro < 0:
            raise HTTPException(422, "Укажите hash транзакции TRON и комиссию USDT")
        tx_hash = tx_hash.lower()
        if await session.scalar(select(ReferralPayout.id).where(ReferralPayout.tx_hash == tx_hash, ReferralPayout.is_test == row.is_test).limit(1)):
            raise HTTPException(409, "Эта транзакция уже привязана к выплате")
        row.status, row.tx_hash, row.network_fee_micro = "paid", tx_hash, fee_micro
        await entry(session, key=f"payout:{ident}:paid", is_test=row.is_test, kind="paid", owner=owner,
            payout=ident, balance=-row.amount_micro, reserved=-row.amount_micro, paid=row.amount_micro,
            actor=actor, metrics={"paid_count": 1, "network_fee_micro": fee_micro})
    elif action == "release" and row.status == "review" and len(reason.strip()) >= 10:
        row.status, row.reason = "rejected", reason.strip()[:512]
        await entry(session, key=f"payout:{ident}:reject", is_test=row.is_test, kind="rejected", owner=owner,
            payout=ident, reserved=-row.amount_micro, actor=actor, metrics={"rejected": 1})
    elif action == "review" and row.status == "processing" and len(reason.strip()) >= 3:
        row.status, row.reason = "review", reason.strip()[:512]
    else:
        raise HTTPException(409, "Действие недоступно. После начала перевода резерв снимается только после финансовой сверки")
    row.revision += 1
    row.actor, row.updated_at = actor, utcnow()
    await entry(session, key=f"payout:{ident}:action:{row.revision}", is_test=row.is_test, kind="audit", owner=owner,
        payout=ident, actor=actor)
    user = await session.get(Customer, row.customer_id)
    title = {"processing": "Вывод в обработке", "paid": "Выплата подтверждена администратором",
             "rejected": "Заявка отклонена", "review": "Вывод на сверке"}[row.status]
    notify(session, settings, keyring, user, title,
        f"Сумма: <b>{money(row.amount_micro)} USDT</b>\n" + (f"Транзакция: <code>{row.tx_hash}</code>" if row.tx_hash else escape(row.reason)))
    return row
