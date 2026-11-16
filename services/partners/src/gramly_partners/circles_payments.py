"""Purchase credits using the existing Crypto Pay client and verified receipts."""
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from .circles_bot import KINDS
from .circles_models import Author, AuthorAccess, ClipAccess, Customer, Order
from .circles_ui import markup
from .crypto_pay import CryptoPayError, decimal_value
from .models import utcnow
from .payments import _claim, _defer, _invoice_markup, enabled, enqueue, payment_time, provider_ready, usd

PREFIX = "gramlypartners:circles:"
ACTIVE = ("queued", "creating", "pending", "invoice_unknown")


def reference(raw: dict) -> str:
    value = raw.get("invoice_id")
    return str(value) if type(value) is int and value > 0 else ""


def invoice_matches(order, raw, *, is_test):
    return (order.is_test == is_test and raw.get("payload") == PREFIX + order.id
            and bool(reference(raw)) and order.provider_invoice_id in (None, reference(raw))
            and raw.get("currency_type") == "fiat" and raw.get("fiat") == "USD"
            and decimal_value(raw.get("amount")) == Decimal(order.price_cents) / 100)


async def settle(session, keyring, raw: dict, *, is_test: bool) -> None:
    payload = raw.get("payload")
    if not isinstance(payload, str) or not payload.startswith(PREFIX):
        return
    order = await session.scalar(select(Order).where(Order.id == payload.removeprefix(PREFIX)).with_for_update())
    if not order or order.is_test != is_test or order.status in {"paid", "review"}:
        return
    try:
        paid = payment_time(raw.get("paid_at"))
        valid = (invoice_matches(order, raw, is_test=is_test) and raw.get("status") == "paid"
                 and raw.get("paid_asset") in {"USDT", "TON"} and bool(decimal_value(raw.get("paid_amount")))
                 and paid is not None)
    except CryptoPayError:
        valid = False
    if not valid:
        order.status, order.last_error_code = "review", "invoice_mismatch"
        return
    user = (await session.scalars(select(Customer).where(Customer.id == order.customer_id,
        Customer.is_test == is_test).with_for_update())).one()
    receipt = {"chat_id": user.telegram_id}
    if order.purchase:
        await session.execute(insert(ClipAccess).values([
            {"customer_id": user.id, "clip_id": item["id"]} for item in order.purchase["clips"]
        ]).on_conflict_do_nothing())
        if order.kind == "author":
            await session.execute(insert(AuthorAccess).values(customer_id=user.id, author_id=order.target_id)
                                  .on_conflict_do_nothing())
        author_id = order.purchase.get("author_id")
        author = await session.get(Author, author_id) if type(author_id) is int else None
        message = "Оплачено. Покупка доступна в истории."
        if author and author.resale_allowed and author.telegram_username:
            message += f"\nКонтакт автора: @{author.telegram_username}"
        receipt.update(text=message, protect_content=True,
                       reply_markup=markup([[("Открыть покупку", f"bought:{order.id}")]]))
    else:
        setattr(user, order.kind, getattr(user, order.kind) + order.units)
        receipt["text"] = f"Оплачено. Начислено {order.units} {KINDS[order.kind]}."
    order.status, order.paid_at, order.provider_invoice_id = "paid", paid, reference(raw)
    order.last_error_code = None
    enqueue(session, keyring, None, user.telegram_id, "sendMessage", receipt)


def show_invoice(session, keyring, user, order, raw):
    url = raw.get("bot_invoice_url")
    parsed = urlsplit(url) if isinstance(url, str) else None
    if not parsed or parsed.scheme != "https" or parsed.netloc != "t.me" or not parsed.path.strip("/"):
        raise CryptoPayError("crypto_pay_invoice_url_invalid", ambiguous=True)
    if not order.invoice_url:
        enqueue(session, keyring, None, user.telegram_id, "sendMessage", {
            "chat_id": user.telegram_id, "text": "Счёт готов. Оплатите заказ по ссылке.",
            "reply_markup": _invoice_markup(url),
        })
    order.invoice_url = url


async def step(sessions, settings, crypto, keyring):
    claimed = await _claim(sessions, Order, ACTIVE)
    if not claimed:
        return False
    is_test = settings.payment_environment == "test"
    if claimed.is_test != is_test or not provider_ready(settings, "crypto_pay"):
        await _defer(sessions, Order, claimed, "provider_disabled", 300)
        return True
    creating = claimed.status == "queued"
    if creating:
        async with sessions() as session, session.begin():
            order = await locked_order(session, claimed)
            if not order or order.status == "paid":
                return True
            direct = order.kind in {"clip", "author"}
            if settings.circles_direct_sales:
                checkout = settings.circles_direct_checkout_enabled and (direct or order.kind == "views")
            else:
                checkout = settings.circles_checkout_enabled and not direct
            if not settings.circles_enabled or not checkout or not enabled(settings, "crypto_pay"):
                order.status = "cancelled"
                order.lease_token = order.lease_until = None
                return True
            if order.expires_at <= utcnow():
                order.status = "expired"
                order.lease_token = order.lease_until = None
                return True
            # A crash beyond this point can only reconcile the original payload.
            order.status = "creating"
    try:
        if creating:
            label = {"clip": "Кружок и контакт автора", "author": "Анкета и кружки автора"}.get(claimed.kind)
            if label is None:
                label = f"{claimed.units} {KINDS[claimed.kind]}"
            raw = await crypto.create_invoice(usd(claimed.price_cents), PREFIX + claimed.id,
                f"Кружочки · {label}", settings.payment_invoice_ttl_seconds)
            matches = [raw]
            invoices = matches
        else:
            invoices = await crypto.invoices(invoice_id=claimed.provider_invoice_id, offset=claimed.reconcile_offset)
            matches = [item for item in invoices if item.get("payload") == PREFIX + claimed.id]
        async with sessions() as session, session.begin():
            order = await locked_order(session, claimed)
            if order is None:
                return True
            order.lease_token = order.lease_until = None
            if order.status in {"paid", "review"}:
                return True
            order.due_at = utcnow() + timedelta(seconds=settings.payment_poll_seconds)
            if not matches:
                order.status = "invoice_unknown"
                order.reconcile_offset = claimed.reconcile_offset + 100 if len(invoices) == 100 else 0
                order.last_error_code = "invoice_not_found"
                if len(invoices) < 100 and utcnow() > order.expires_at + timedelta(hours=24):
                    order.status = "review"
                return True
            if len(matches) != 1 or not invoice_matches(order, matches[0], is_test=is_test):
                order.status, order.last_error_code = "review", "invoice_mismatch"
                return True
            raw = matches[0]
            if raw.get("status") == "paid":
                await settle(session, keyring, raw, is_test=is_test)
            elif raw.get("status") == "expired":
                order.status, order.provider_invoice_id = "expired", reference(raw)
            elif raw.get("status") == "active":
                user = await session.get(Customer, order.customer_id)
                show_invoice(session, keyring, user, order, raw)
                order.status, order.provider_invoice_id, order.last_error_code = "pending", reference(raw), None
            else:
                order.status, order.last_error_code = "review", "invoice_status_invalid"
    except (CryptoPayError, ValueError, KeyError) as exc:
        await _defer(sessions, Order, claimed, getattr(exc, "code", "invoice_invalid"))
    return True


async def locked_order(session, claimed):
    return await session.scalar(select(Order).where(Order.id == claimed.id, Order.lease_token == claimed.lease_token)
                                .with_for_update())
