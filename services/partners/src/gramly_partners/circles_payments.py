"""Storefront invoices and verified payment receipts."""
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from html import escape
from urllib.parse import urlsplit
from uuid import UUID

from gramly_gateways import DESCRIPTION
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from .circles_bot import KINDS, sale_offer
from .circles_models import Author, AuthorAccess, ClipAccess, Customer, Order, Pack
from .circles_ui import invoice_message, markup, payment_message
from .crypto_pay import CryptoPayError, decimal_value
from .models import utcnow
from .payments import (
    _claim,
    _defer,
    _receipt,
    enabled,
    enqueue,
    payment_time,
    provider_ready,
    usd,
)
from .telegram import TelegramError

PREFIX = "gramlypartners:circles:"
STARS_PREFIX = "circles:stars:"
ACTIVE = ("queued", "creating", "pending", "invoice_unknown")


def reference(raw: dict) -> str:
    value = raw.get("invoice_id")
    return str(value) if type(value) is int and value > 0 else ""


def invoice_matches(order, raw, *, is_test):
    return (order.provider == "crypto_pay" and order.is_test == is_test and raw.get("payload") == PREFIX + order.id
            and bool(reference(raw)) and order.provider_invoice_id in (None, reference(raw))
            and raw.get("currency_type") == "fiat" and raw.get("fiat") == "USD"
            and decimal_value(raw.get("amount")) == Decimal(order.price_cents) / 100)


async def settle(session, keyring, raw: dict, *, is_test: bool, settings=None) -> None:
    payload = raw.get("payload")
    if not isinstance(payload, str) or not payload.startswith(PREFIX):
        return
    order = await session.scalar(select(Order).where(Order.id == payload.removeprefix(PREFIX)).with_for_update())
    if not order or order.provider != "crypto_pay" or order.is_test != is_test or order.status in {"paid", "review"}:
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
    await fulfill(session, keyring, user, order, paid, reference(raw), settings=settings)


async def fulfill(session, keyring, user, order, paid, provider_invoice_id, *, settings=None):
    from .circles_promotions import promised
    gift_promised = await promised(session, user, order, settings, paid_at=paid)
    if settings is not None:
        from .circles_referrals import obligation
        await obligation(session, settings, user, order, paid)
    receipt = {"chat_id": user.telegram_id, "_circles_paid": order.id}
    if order.purchase:
        await session.execute(insert(ClipAccess).values([
            {"customer_id": user.id, "clip_id": item["id"]} for item in order.purchase["clips"]
        ]).on_conflict_do_update(index_elements=[ClipAccess.customer_id, ClipAccess.clip_id], set_={"access_kind": "permanent"}))
        if order.kind == "author":
            await session.execute(insert(AuthorAccess).values(customer_id=user.id, author_id=order.target_id)
                                  .on_conflict_do_nothing())
        author_id = order.purchase.get("author_id")
        author = await session.get(Author, author_id) if type(author_id) is int else None
        message = "Покупка доступна в истории."
        if gift_promised:
            message += "\n🎁 Подбираем вашу случайную анкету в подарок. Она тоже останется в «Моих покупках»."
        if author and author.resale_allowed and author.telegram_username:
            message += f"\nКонтакт автора: @{escape(author.telegram_username)}"
        receipt.update(payment_message("Оплата подтверждена", message, icon="tasks"), protect_content=True,
                       reply_markup=markup([[("Открыть покупку", f"bought:{order.id}")]]))
    else:
        setattr(user, order.kind, getattr(user, order.kind) + order.units)
        receipt.update(payment_message("Оплата подтверждена",
            f"Начислено: <b>{order.units} {KINDS[order.kind]}</b>.\nПриятного просмотра!", icon="tasks"))
        if settings is not None and order.kind == "views":
            from .circles_random import return_buttons
            if rows := return_buttons(user, settings):
                receipt["reply_markup"] = markup(rows)
    order.status, order.paid_at, order.provider_invoice_id = "paid", paid, provider_invoice_id
    order.last_error_code = None
    from .interface_transport import payment_notice
    payment_notice(session, settings, keyring, user, receipt)


def show_invoice(session, keyring, user, order, raw):
    url = raw.get("bot_invoice_url")
    from .circles_promotions import note as promotion_note
    parsed = urlsplit(url) if isinstance(url, str) else None
    if not parsed or parsed.scheme != "https" or parsed.netloc != "t.me" or not parsed.path.strip("/"):
        raise CryptoPayError("crypto_pay_invoice_url_invalid", ambiguous=True)
    if not order.invoice_url and not order.cancelled_at:
        settings = session.info.get("transport_settings")
        sender = order.interface_bot_id or (settings.legacy_interface_bot_id if settings else None)
        enqueue(session, keyring, None, user.telegram_id, "sendMessage", {
            "chat_id": user.telegram_id, **invoice_message(order.id, url, f"К оплате: <b>{usd(order.price_cents)} USD</b>." + promotion_note(order.purchase)),
        }, interface_bot_id=sender)
    order.invoice_url = url


async def step(sessions, settings, crypto, keyring):
    claimed = await _claim(sessions, Order, ACTIVE, Order.provider == "crypto_pay")
    if not claimed:
        return False
    is_test = settings.payment_environment == "test"
    if claimed.is_test != is_test or not provider_ready(settings, "crypto_pay"):
        await _defer(sessions, Order, claimed, "provider_disabled", 300)
        return True
    creating = claimed.status == "queued"
    from .interface_transport import origin
    if creating and origin(settings, claimed) != settings.interface_bot_id:
        async with sessions() as session, session.begin():
            session.info["transport_settings"] = settings
            order = await locked_order(session, claimed)
            if order:
                order.status, order.last_error_code = "cancelled", "interface_retired"
                order.lease_token = order.lease_until = None
        return True
    if creating:
        async with sessions() as session, session.begin():
            session.info["transport_settings"] = settings
            order = await locked_order(session, claimed)
            if not order or order.status == "paid":
                return True
            direct = order.kind in {"clip", "author"}
            if settings.circles_direct_sales:
                checkout = settings.circles_direct_checkout_enabled and (direct or order.kind == "views")
            else:
                checkout = settings.circles_checkout_enabled and not direct
            if (not settings.circles_enabled or not checkout
                    or not enabled(settings, "crypto_pay")):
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
                DESCRIPTION, settings.payment_invoice_ttl_seconds)
            matches = [raw]
            invoices = matches
        else:
            invoices = await crypto.invoices(invoice_id=claimed.provider_invoice_id, offset=claimed.reconcile_offset)
            matches = [item for item in invoices if item.get("payload") == PREFIX + claimed.id]
        provider_cancelled = False
        if (claimed.cancelled_at and len(matches) == 1 and matches[0].get("status") == "active"
                and invoice_matches(claimed, matches[0], is_test=is_test)):
            provider_cancelled = await crypto.call("deleteInvoice", {"invoice_id": int(reference(matches[0]))})
            if provider_cancelled is not True:
                raise CryptoPayError("invoice_cancellation_unconfirmed", ambiguous=True)
        async with sessions() as session, session.begin():
            session.info["transport_settings"] = settings
            order = await locked_order(session, claimed)
            if order is None:
                return True
            order.lease_token = order.lease_until = None
            if order.status in {"paid", "review"}:
                return True
            order.due_at = utcnow() + timedelta(seconds=settings.payment_poll_seconds)
            if provider_cancelled:
                order.status, order.provider_invoice_id = "cancelled", reference(matches[0])
                return True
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
                await settle(session, keyring, raw, is_test=is_test, settings=settings)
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


def stars_enabled(settings):
    return (settings.circles_enabled and settings.circles_direct_sales and settings.circles_stars_checkout_enabled
            and settings.circles_direct_checkout_enabled and provider_ready(settings, "telegram_stars")
            and bool(settings.payment_support_username))


async def stars_invoice_step(sessions, settings, telegram, keyring):
    claimed = await _claim(sessions, Order, ("queued",), Order.provider == "telegram_stars")
    if not claimed:
        return False
    from .interface_transport import origin
    async with sessions() as session, session.begin():
        session.info["transport_settings"] = settings
        order = await locked_order(session, claimed)
        if not order:
            return True
        if order.cancelled_at or origin(settings, order) != settings.interface_bot_id or order.expires_at <= utcnow() or not stars_enabled(settings) or (
            order.is_test != settings.telegram_test_environment
        ):
            order.status = "expired" if order.expires_at <= utcnow() else "cancelled"
            order.lease_token = order.lease_until = None
            return True
    label = {"clip": "Кружок и контакт автора", "author": "Анкета и кружки автора"}.get(claimed.kind)
    if label is None:
        label = f"{claimed.units} {KINDS[claimed.kind]}"
    try:
        url = await telegram.call(settings.interface_bot_token, "createInvoiceLink", {
            "title": DESCRIPTION, "description": DESCRIPTION, "payload": STARS_PREFIX + claimed.id,
            "provider_token": "", "currency": "XTR",
            "prices": [{"label": label, "amount": claimed.stars_amount}],
        })
        parsed = urlsplit(url) if isinstance(url, str) else None
        if not parsed or parsed.scheme != "https" or parsed.netloc != "t.me" or not parsed.path.strip("/"):
            raise TelegramError("stars_invoice_url_invalid")
    except (TelegramError, ValueError) as exc:
        await _defer(sessions, Order, claimed, getattr(exc, "code", "stars_invoice_url_invalid"))
        return True
    async with sessions() as session, session.begin():
        session.info["transport_settings"] = settings
        order = await locked_order(session, claimed)
        if not order:
            return True
        order.lease_token = order.lease_until = None
        if order.expires_at <= utcnow():
            order.status = "expired"
            return True
        user = await session.get(Customer, order.customer_id)
        if order.cancelled_at:
            order.status, order.invoice_url = "cancelled", url
            return True
        order.status, order.invoice_url, order.last_error_code = "pending", url, None
        enqueue(session, keyring, None, user.telegram_id, "sendMessage", {
            "chat_id": user.telegram_id, **invoice_message(order.id, url, f"К оплате: <b>{order.stars_amount} Stars</b>."),
        })
    return True


async def stars_quote_current(session, order):
    if order.pack_id:
        pack = await session.get(Pack, order.pack_id)
        return bool(pack and pack.published and pack.units == order.units and pack.kind == order.kind
                    and pack.stars_price == order.stars_amount)
    return await sale_offer(session, order.kind, order.target_id, stars=True) == (order.stars_amount, {k:v for k,v in order.purchase.items() if k != "promotion"})


async def process_stars_update(session, settings, keyring, update, *, bot_id, ingress_is_test):
    query = update.get("pre_checkout_query")
    message = update.get("message") or {}
    kind = "refund" if isinstance(message.get("refunded_payment"), dict) else "payment"
    raw = query if isinstance(query, dict) else message.get(
        "refunded_payment" if kind == "refund" else "successful_payment")
    if not isinstance(raw, dict):
        return False
    payload = raw.get("invoice_payload")
    if not isinstance(payload, str) or not payload.startswith(STARS_PREFIX) or bot_id is not None:
        return False
    actor = (query if isinstance(query, dict) else message).get("from") or {}
    buyer = actor.get("id")
    chat = message.get("chat") or {}
    if kind == "refund" and buyer is None and chat.get("type") == "private":
        buyer = chat.get("id")
    if type(buyer) is not int or not 0 < buyer < 2**63:
        return True

    order_id = payload.removeprefix(STARS_PREFIX)
    try:
        if str(UUID(order_id)) != order_id:
            order_id = None
    except ValueError:
        order_id = None
    order = await session.scalar(select(Order).where(
        Order.id == order_id, Order.provider == "telegram_stars", Order.is_test == ingress_is_test
    ).with_for_update()) if order_id else None
    user = await session.scalar(select(Customer).where(
        Customer.id == order.customer_id, Customer.telegram_id == buyer, Customer.is_test == ingress_is_test
    ).with_for_update()) if order else None
    from .interface_transport import origin
    ingress_origin = session.info.get("interface_origin", settings.legacy_interface_bot_id)
    valid = (user is not None and origin(settings, order) == ingress_origin and ingress_is_test == settings.telegram_test_environment
             and raw.get("currency") == "XTR" and type(raw.get("total_amount")) is int
             and raw["total_amount"] == order.stars_amount)
    if isinstance(query, dict):
        query_id = query.get("id")
        if not isinstance(query_id, str) or not 0 < len(query_id) <= 128:
            return True
        accepted = (valid and stars_enabled(settings) and order.status == "pending" and not order.cancelled_at
                    and order.expires_at > utcnow() and order.checkout_query_id in (None, query_id))
        if accepted and order.checkout_query_id is None and not await stars_quote_current(session, order):
            order.status, order.last_error_code = "cancelled", "stars_quote_changed"
            accepted = False
        response = {"pre_checkout_query_id": query_id, "ok": bool(accepted)}
        if accepted:
            order.checkout_query_id = query_id
        else:
            response["error_message"] = "Счёт недоступен. Откройте покупку заново или обратитесь в /paysupport."
        enqueue(session, keyring, None, buyer, "answerPreCheckoutQuery", response)
        return True

    charge = raw.get("telegram_payment_charge_id")
    if not isinstance(charge, str) or not 0 < len(charge) <= 512:
        return True
    reference = "stars:" + sha256(charge.encode()).hexdigest()
    if ingress_origin != settings.legacy_interface_bot_id:
        reference = f"bot:{ingress_origin}:" + reference
    receipt, fresh = await _receipt(
        session, keyring, provider="circles_stars", reference=reference, kind=kind, order=None,
        bot_id=None, buyer=buyer, currency=str(raw.get("currency", "")), amount=str(raw.get("total_amount", "")),
        raw=raw, is_test=ingress_is_test,
    )
    if not fresh:
        return True
    if not valid or not order.checkout_query_id:
        receipt.status = "unmatched"
    elif kind == "refund":
        receipt.status = "review"
        if order.status == "pending" or order.provider_invoice_id == reference:
            order.provider_invoice_id = reference
            order.status, order.last_error_code = "refunded", "refund_access_review"
            from .circles_referrals import refund
            await refund(session, order.id)
    elif order.status == "pending":
        paid = payment_time(message.get("date"))
        if paid is None:
            receipt.status = "review"
            order.status, order.last_error_code = "review", "stars_payment_time_invalid"
        else:
            await fulfill(session, keyring, user, order, paid, reference, settings=settings)
            receipt.status = "applied"
    else:
        receipt.status = "review"
        order.last_error_code = "stars_payment_needs_review"
    return True
