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


async def offer(session, kind, ident, method):
    from .circles_bot import sale_offer
    rubles = method in {"sbp", "card"}
    currency = "RUB" if rubles else "USD"
    if kind in {"views", "reveals"}:
        pack = await session.get(Pack, ident)
        if not pack or not pack.published or pack.kind != kind:
            return None
        amount = pack.rub_price_cents if rubles else pack.price_cents
        return (amount, currency, {"kind": kind, "units": pack.units}) if amount else None
    result = await sale_offer(session, kind, ident, rubles=rubles)
    return (result[0], currency, result[1]) if result else None


def ticket(quote):
    return hashlib.sha256(json.dumps(quote, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:12]


def button(method, kind, ident, quote):
    method_code = next(k for k, v in CODES.items() if v == method)
    kind_code = next(k for k, v in KINDS.items() if v == kind)
    return f"cash:{method_code}:{kind_code}:{ident}:{ticket(quote)}"


async def buy(session, settings, keyring, user, method, kind, ident, revision, *, request_key):
    from .circles_bot import active_target, send
    from .payments import enqueue
    if (not available(settings, method) or user.is_test != settings.gateway_test
            or settings.gateway_test != (settings.payment_environment == "test")
            or settings.gateway_test != settings.telegram_test_environment):
        send(session, keyring, user.telegram_id, "Этот способ оплаты пока недоступен.")
        return
    quote = await offer(session, kind, ident, method)
    if not quote or ticket(quote) != revision:
        send(session, keyring, user.telegram_id, "Предложение изменилось. Выберите тариф ещё раз.",
             [[("Выбрать способ оплаты", "shop:views:0")]])
        return
    if kind in {"clip", "author"}:
        from .circles_bot import paid_target
        if await paid_target(session, user, kind, ident):
            send(session, keyring, user.telegram_id, "Покупка уже доступна в истории.")
            return
        order = await active_target(session, user, kind, ident)
    else:
        order = await session.scalar(select(Order).where(Order.customer_id == user.id, Order.pack_id == ident,
            Order.status.in_(("queued", "creating", "pending", "invoice_unknown", "review")))
            .order_by(Order.created_at.desc()).limit(1))
    if order:
        if order.invoice_url:
            enqueue(session, keyring, None, user.telegram_id, "sendMessage", {
                "chat_id": user.telegram_id, **invoice_message(order.id, order.invoice_url, "Счёт на эту покупку уже готов.")})
        else:
            send(session, keyring, user.telegram_id, "Счёт уже создаётся или проверяется. Повторно платить не нужно.")
        return
    amount, currency, purchase = quote
    order = Order(customer_id=user.id, pack_id=ident if kind in {"views", "reveals"} else None,
        kind=kind, target_id=ident if kind in {"clip", "author"} else None,
        purchase=purchase if kind in {"clip", "author"} else None,
        units=len(purchase["clips"]) if kind in {"clip", "author"} else purchase["units"],
        provider="hosted", price_cents=None, stars_amount=None, gateway_amount=amount,
        gateway_currency=currency, gateway_method=method, is_test=user.is_test,
        expires_at=utcnow() + timedelta(seconds=settings.payment_invoice_ttl_seconds))
    session.add(order)
    await session.flush()
    await checkout_intent(session, GatewayCheckout, key=f"circles:{user.id}:{request_key}",
        target_kind="circles", target_id=order.id, payer_id=user.id, method=method, amount=amount,
        currency=currency, is_test=user.is_test, snapshot={"kind": kind, "target": ident, "quote": purchase},
        expires_at=order.expires_at)
    send(session, keyring, user.telegram_id, "Готовим счёт. Итоговая сумма с комиссией появится на странице оплаты.")


async def notify(session, settings, keyring, row, event):
    from .circles_analytics_models import AnalyticsFinanceChange
    if event == "observed":
        session.add(AnalyticsFinanceChange(kind="order", source=row.target_id))
        return
    from .payments import enqueue
    order = await session.get(Order, row.target_id, with_for_update=True)
    user = await session.get(Customer, row.payer_id)
    if not order or not user or order.customer_id != user.id or order.is_test != row.is_test:
        raise GatewayError("purchase_owner_mismatch")
    order.last_error_code = row.error
    if event == "invoice":
        order.invoice_url, order.status = row.invoice_url, "pending"
        order.provider_invoice_id = row.id
        total = (f"К оплате с комиссией: <b>{Decimal(row.charged_amount) / 100:.2f} {row.currency}</b>." if row.charged_amount is not None
                 else "Итоговую сумму с комиссией покажет платёжный сервис.")
        enqueue(session, keyring, None, user.telegram_id, "sendMessage", {"chat_id": user.telegram_id,
            **invoice_message(order.id, row.invoice_url,
                f"Тариф: <b>{row.amount // 100}.{row.amount % 100:02d} {row.currency}</b>.\n{total}")})
    else:
        order.status = "review" if event == "review" else "expired" if event == "expired" else "cancelled"
        enqueue(session, keyring, None, user.telegram_id, "sendMessage", {"chat_id": user.telegram_id,
            **payment_message("Оплата пока не подтверждена" if event == "review" else "Счёт недоступен",
                "Платёж проверяется. Повторно платить не нужно.\nПомощь с оплатой — /paysupport." if event == "review"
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
        from .payments import enqueue
        enqueue(session, keyring, None, user.telegram_id, "sendMessage", {"chat_id": user.telegram_id,
            "text": "По платежу зарегистрирован возврат. Корректировку покупки проверяет поддержка: /paysupport."})
    session.add(AnalyticsFinanceChange(kind="order", source=order.id))


async def tick(sessions, settings, keyring, client):
    async def notification(session, row, event):
        await notify(session, settings, keyring, row, event)
    async def fulfillment(session, row, event):
        await apply(session, settings, keyring, row, event)
    return await step(sessions, settings, GatewayCheckout, client, prefix="c_", notify=notification, apply=fulfillment)
