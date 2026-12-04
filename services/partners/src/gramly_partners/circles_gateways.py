"""Hosted Circles payments reuse the existing immutable purchase and fulfillment owners."""
import hashlib
import json
from datetime import timedelta
from decimal import Decimal

from gramly_gateways import GatewayError
from gramly_gateways.runtime import available, step
from gramly_gateways.runtime import enqueue as checkout_intent
from sqlalchemy import select

from .circles_models import Customer, Order, Pack
from .circles_ui import invoice_message, payment_message
from .gateway_models import GatewayCheckout
from .models import utcnow

METHODS = {"sbp": ("СБП · ₽", "balance"), "card": ("Карта РФ · ₽", "purchases"),
           "stripe": ("Карта Stripe · USD", "shop"), "cashcrypto": ("Криптовалюта · USD", "invite")}
CODES = {"s": "sbp", "d": "card", "t": "stripe", "u": "cashcrypto"}
KINDS = {"v": "views", "r": "reveals", "c": "clip", "a": "author"}
USD_MINIMUM_METHODS = {"stripe", "cashcrypto"}
USD_MINIMUM_CENTS = 100
USD_MINIMUM_NOTICE = "Для этого способа оплаты доступны тарифы от 1.00 USD. Выберите другой тариф или способ оплаты."
CARD_MINIMUM_CENTS = 5000
CARD_MINIMUM_NOTICE = "Для оплаты картой РФ доступны тарифы от 50.00 ₽. Выберите другой тариф или способ оплаты."


async def offer(session, kind, ident, method, *, user=None):
    from .circles_bot import sale_offer
    rubles = method in {"sbp", "card"}
    currency = "RUB" if rubles else "USD"
    if kind in {"views", "reveals"}:
        pack = await session.get(Pack, ident)
        if not pack or not pack.published or pack.kind != kind:
            return None
        amount = pack.rub_price_cents if rubles else pack.price_cents
        return (amount, currency, {"kind": kind, "units": pack.units}) if amount else None
    result = await sale_offer(session, kind, ident, rubles=rubles, user=user)
    return (result[0], currency, result[1]) if result else None


def ticket(quote):
    return hashlib.sha256(json.dumps(quote, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:12]


def button(method, kind, ident, quote):
    method_code = next(k for k, v in CODES.items() if v == method)
    kind_code = next(k for k, v in KINDS.items() if v == kind)
    return f"cash:{method_code}:{kind_code}:{ident}:{ticket(quote)}"


async def buy(session, settings, keyring, user, method, kind, ident, revision, *, request_key):
    from .circles_bot import send
    from .circles_checkout import replace_open
    from .payments import enqueue
    if (not available(settings, method) or user.is_test != settings.gateway_test
            or settings.gateway_test != (settings.payment_environment == "test")
            or settings.gateway_test != settings.telegram_test_environment):
        send(session, keyring, user.telegram_id, "Этот способ оплаты пока недоступен.")
        return
    quote = await offer(session, kind, ident, method, user=user)
    if not quote or ticket(quote) != revision:
        send(session, keyring, user.telegram_id, "Предложение изменилось. Выберите тариф ещё раз.",
             [[("Выбрать способ оплаты", "shop:views:0")]])
        return
    if method == "card" and quote[0] < CARD_MINIMUM_CENTS:
        send(session, keyring, user.telegram_id, CARD_MINIMUM_NOTICE,
             [[("Выбрать способ оплаты", "shop:views:0")]])
        return
    if kind in {"clip", "author"}:
        from .circles_bot import paid_target
        if await paid_target(session, user, kind, ident):
            send(session, keyring, user.telegram_id, "Покупка уже доступна в истории.")
            return
    key = f"circles:{user.id}:{request_key}"
    prior = await session.scalar(select(GatewayCheckout).where(GatewayCheckout.idempotency_key == key))
    if prior and (prior.payer_id != user.id or prior.method != method or prior.snapshot.get("target") != ident
                  or prior.snapshot.get("kind") != kind or prior.is_test != user.is_test):
        raise GatewayError("idempotency_mismatch")
    order = await session.get(Order, prior.target_id) if prior else None
    if order:
        if order.cancelled_at or order.status in {"paid", "refunded", "cancelled", "expired"}:
            send(session, keyring, user.telegram_id, "Этот счёт уже закрыт. Выберите тариф в магазине заново.")
        elif order.invoice_url:
            enqueue(session, keyring, None, user.telegram_id, "sendMessage", {
                "chat_id": user.telegram_id, **invoice_message(order.id, order.invoice_url, "Счёт на эту покупку уже готов.")})
        else:
            message = (USD_MINIMUM_NOTICE + "\nРанее начатая заявка остаётся на сверке."
                       if method in USD_MINIMUM_METHODS and quote[0] < USD_MINIMUM_CENTS
                       else "Счёт уже создаётся или проверяется. Повторно платить не нужно.")
            send(session, keyring, user.telegram_id, message)
        return
    amount, currency, purchase = quote
    if method in USD_MINIMUM_METHODS and amount < USD_MINIMUM_CENTS:
        from .interface_transport import active_orders
        legacy = await session.scalar(select(Order).where(Order.customer_id == user.id,
            Order.is_test == user.is_test, active_orders(session), Order.provider == "hosted",
            Order.gateway_method == method, Order.kind == kind, Order.cancelled_at.is_(None),
            Order.status.in_(("queued", "creating", "pending", "invoice_unknown", "review")),
            Order.pack_id == ident if kind in {"views", "reveals"} else Order.target_id == ident)
            .order_by(Order.created_at.desc()).limit(1))
        if legacy and legacy.invoice_url:
            enqueue(session, keyring, None, user.telegram_id, "sendMessage", {"chat_id": user.telegram_id,
                **invoice_message(legacy.id, legacy.invoice_url, "Ранее созданный счёт остаётся доступен.")})
        else:
            send(session, keyring, user.telegram_id, USD_MINIMUM_NOTICE + (
                "\nРанее начатая заявка остаётся на сверке." if legacy else ""))
        return
    if not await replace_open(session, keyring, user):
        send(session, keyring, user.telegram_id, "Предыдущий платёж уже обрабатывается. Повторите действие через несколько секунд.")
        return
    order = Order(customer_id=user.id, pack_id=ident if kind in {"views", "reveals"} else None,
        kind=kind, target_id=ident if kind in {"clip", "author"} else None,
        purchase=purchase if kind in {"clip", "author"} else None,
        units=len(purchase["clips"]) if kind in {"clip", "author"} else purchase["units"],
        provider="hosted", price_cents=None, stars_amount=None, gateway_amount=amount,
        gateway_currency=currency, gateway_method=method, is_test=user.is_test,
        expires_at=utcnow() + timedelta(seconds=settings.payment_invoice_ttl_seconds))
    session.add(order)
    await session.flush()
    from .circles_promotions import created
    await created(session, order)
    await checkout_intent(session, GatewayCheckout, key=key,
        target_kind="circles", target_id=order.id, payer_id=user.id, method=method, amount=amount,
        currency=currency, is_test=user.is_test, snapshot={"kind": kind, "target": ident, "quote": purchase},
        expires_at=order.expires_at)
    send(session, keyring, user.telegram_id, "Готовим счёт. Итоговая сумма с комиссией появится на странице оплаты.")


async def notify(session, settings, keyring, row, event):
    from .circles_analytics_models import AnalyticsFinanceChange
    from .circles_promotions import note as promotion_note
    if event == "observed":
        session.add(AnalyticsFinanceChange(kind="order", source=row.target_id))
        return
    from .payments import enqueue
    order = await session.get(Order, row.target_id, with_for_update=True)
    user = await session.get(Customer, row.payer_id)
    if not order or not user or order.customer_id != user.id or order.is_test != row.is_test:
        raise GatewayError("purchase_owner_mismatch")
    from .interface_transport import origin
    session.info["interface_origin"] = origin(settings, order)
    order.last_error_code = row.error
    if event == "invoice":
        order.invoice_url, order.status = row.invoice_url, "pending"
        order.provider_invoice_id = row.id
        if order.cancelled_at:
            return
        total = (f"К оплате с комиссией: <b>{Decimal(row.charged_amount) / 100:.2f} {row.currency}</b>." if row.charged_amount is not None
                 else "Итоговую сумму с комиссией покажет платёжный сервис.")
        enqueue(session, keyring, None, user.telegram_id, "sendMessage", {"chat_id": user.telegram_id,
            **invoice_message(order.id, row.invoice_url,
                f"Тариф: <b>{row.amount // 100}.{row.amount % 100:02d} {row.currency}</b>.\n{total}" + promotion_note(order.purchase))})
    else:
        order.status = "review" if event == "review" else "expired" if event == "expired" else "cancelled"
        if not order.cancelled_at:
            enqueue(session, keyring, None, user.telegram_id, "sendMessage", {"chat_id": user.telegram_id,
            **payment_message("Платёж проверяется" if event == "review" else "Счёт недоступен",
                "Повторно платить не нужно.\nПомощь с оплатой — /paysupport." if event == "review"
                else "Оплата не подтверждена. Выберите способ оплаты в магазине заново.", icon="info")})
    session.add(AnalyticsFinanceChange(kind="order", source=order.id))


async def apply(session, settings, keyring, row, event):
    from .circles_analytics_models import AnalyticsFinanceChange
    from .circles_payments import fulfill
    user = await session.scalar(select(Customer).where(Customer.id == row.payer_id,
        Customer.is_test == row.is_test).with_for_update())
    order = await session.get(Order, row.target_id, with_for_update=True)
    if (not user or not order or order.customer_id != user.id or order.provider != "hosted"
            or (order.gateway_amount, order.gateway_currency, order.gateway_method) != (row.amount, row.currency, row.method)):
        raise GatewayError("purchase_owner_mismatch")
    if event == "paid" and order.status != "paid":
        await fulfill(session, keyring, user, order, row.paid_at or utcnow(), row.id, settings=settings)
    elif event == "refunded" and order.status != "refunded":
        # Spent views and shared clip access cannot safely be subtracted from an unrelated purchase.
        order.status, order.last_error_code = "refunded", "refund_access_review"
        from .circles_referrals import refund
        await refund(session, order.id)
        from .interface_transport import payment_notice
        payment_notice(session, settings, keyring, user, {"chat_id": user.telegram_id,
            "text": "По платежу зарегистрирован возврат. Корректировку покупки проверяет поддержка: /paysupport."})
    session.add(AnalyticsFinanceChange(kind="order", source=order.id))


async def tick(sessions, settings, keyring, client):
    from sqlalchemy import or_
    async with sessions() as session, session.begin():
        old = (await session.scalars(select(GatewayCheckout).join(Order, GatewayCheckout.target_id == Order.id)
            .where(GatewayCheckout.target_kind == "circles", GatewayCheckout.status.in_(("queued", "fallback")),
                GatewayCheckout.external_id.is_(None),
                or_(GatewayCheckout.lease_until.is_(None), GatewayCheckout.lease_until < utcnow()),
                (Order.interface_bot_id != settings.interface_bot_id) | (
                    Order.interface_bot_id.is_(None) if settings.legacy_interface_bot_id != settings.interface_bot_id else False))
            .limit(20).with_for_update(of=GatewayCheckout, skip_locked=True))).all() if settings.retired_interface_bot_id else []
        for row in old:
            row.status, row.error = "failed", "interface_retired"
            order = await session.get(Order, row.target_id, with_for_update=True)
            order.status, order.last_error_code = "cancelled", "interface_retired"
    if old:
        return True
    async def notification(session, row, event):
        await notify(session, settings, keyring, row, event)
    async def fulfillment(session, row, event):
        await apply(session, settings, keyring, row, event)
    return await step(sessions, settings, GatewayCheckout, client, prefix="c_", notify=notification, apply=fulfillment)
