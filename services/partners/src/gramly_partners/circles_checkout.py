"""Closing the payment UI must never erase an in-flight payment."""
from sqlalchemy import select

from .circles_models import Order
from .gateway_models import GatewayCheckout
from .interface_transport import active_orders, origin
from .models import utcnow
from .payments import enqueue

OPEN = ("queued", "creating", "pending", "invoice_unknown", "review")


def remove_buttons(session, keyring, user, order, messages=None):
    settings = session.info.get("transport_settings")
    if settings and origin(settings, order) != settings.interface_bot_id:
        return
    messages = (order.invoice_message_ids or []) if messages is None else messages
    for message in messages:
        enqueue(session, keyring, None, user.telegram_id, "editMessageReplyMarkup", {
            "chat_id": user.telegram_id, "message_id": message,
            "reply_markup": {"inline_keyboard": []}, "_circles_cleanup": True})


async def cancel(session, keyring, user, ident, *, all_origins=False):
    query = select(Order).where(Order.id == ident, Order.customer_id == user.id,
                                Order.is_test == user.is_test)
    if not all_origins:
        query = query.where(active_orders(session))
    # The settlement worker can already own this row while waiting for the customer lock.
    order = await session.scalar(query.with_for_update(skip_locked=True).execution_options(populate_existing=True))
    if order is None:
        return "unavailable"
    if order.status in {"paid", "refunded"} or order.paid_at is not None:
        return "paid"
    if order.cancelled_at is not None:
        return "closed"
    if order.provider == "hosted":
        checkout_id = await session.scalar(select(GatewayCheckout.id).where(
            GatewayCheckout.target_kind == "circles", GatewayCheckout.target_id == order.id))
        checkout = await session.scalar(select(GatewayCheckout).where(GatewayCheckout.id == checkout_id)
            .with_for_update(skip_locked=True)) if checkout_id else None
        if checkout_id and checkout is None:
            return "busy"
        if checkout and (checkout.payer_id != user.id or checkout.is_test != user.is_test):
            return "unavailable"
        if checkout and (checkout.status in {"paid", "refunded"} or checkout.paid_at or checkout.applied_at):
            return "paid"
        if checkout and checkout.status in {"queued", "fallback"} and not checkout.external_id and not checkout.lease:
            checkout.status, checkout.error = "failed", "checkout_cancelled"
            order.status = "cancelled"
    elif order.status == "queued" and (order.provider == "telegram_stars" or not order.lease_token):
        order.status = "cancelled"
    order.cancelled_at = utcnow()
    remove_buttons(session, keyring, user, order)
    from .circles_analytics_models import AnalyticsFinanceChange
    session.add(AnalyticsFinanceChange(kind="order", source=order.id))
    return "closed"


async def replace_open(session, keyring, user):
    ids = list(await session.scalars(select(Order.id).where(Order.customer_id == user.id,
        Order.is_test == user.is_test, active_orders(session), Order.status.in_(OPEN),
        Order.cancelled_at.is_(None)).order_by(Order.created_at, Order.id).limit(21)))
    for ident in ids[:20]:
        if await cancel(session, keyring, user, ident) != "closed":
            return False
    return len(ids) <= 20
