"""Buyer interaction and paid-bundle delivery; provider I/O stays in payments."""
from __future__ import annotations

import html

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import insert

from . import content, payments
from .buyer_models import BuyerGrant
from .content_models import BundleAssignment, BundleMedia
from .models import CatalogItem, Faq, ManagedBot, Media, ProgramAssignment, Sale, utcnow
from .payment_models import PaymentDomainEvent, PaymentOrder

PAGE_SIZE = 5
MEDIA_PAGE_SIZE = 5


def _button(label, data):
    from .bot import button
    return button(label, "program", data=data)


def _menu():
    return {"inline_keyboard": [
        [_button("Каталог", "buyer:catalog"), _button("Мои покупки", "buyer:purchases")],
        [_button("Профиль", "buyer:profile"), _button("FAQ", "buyer:faq")],
        [_button("Поддержка", "buyer:support")],
    ]}


def _send(session, keyring, bot_id, buyer, text, markup=None):
    payload = {"chat_id": buyer, "text": text, "parse_mode": "HTML",
               "link_preview_options": {"is_disabled": True}}
    if markup:
        payload["reply_markup"] = markup
    payments.enqueue(session, keyring, bot_id, buyer, "sendMessage", payload)


def _number(value, *, maximum=2**31 - 1):
    return int(value) if value.isascii() and value.isdecimal() and len(value) <= 19 and int(value) <= maximum else None


async def _instance(session, bot):
    if not bot or bot.status != "active" or not bot.token_ciphertext:
        return None
    return await session.scalar(select(ProgramAssignment).where(
        ProgramAssignment.bot_id == bot.id, ProgramAssignment.program_id == bot.program_id,
        ProgramAssignment.ended_at.is_(None)))


async def _paid_sale(session, order):
    if not order or order.status != "paid":
        return None
    return await session.scalar(select(Sale).where(
        Sale.order_id == order.id, Sale.status == "confirmed", Sale.owner_id == order.owner_id,
        Sale.bot_id == order.bot_id, Sale.instance_id == order.instance_id,
        Sale.buyer_telegram_id == order.buyer_telegram_id, Sale.bundle_id == order.bundle_id,
        Sale.publication_version == order.publication_version, Sale.provider == order.provider,
        Sale.is_test.is_(order.is_test)))


async def _settlement_bundle(session, order, bot):
    if not bot or bot.status not in {"active", "paused"} or not bot.token_ciphertext:
        return None
    return await session.scalar(select(CatalogItem).join(
        BundleAssignment, BundleAssignment.bundle_id == CatalogItem.id).join(
        ProgramAssignment, ProgramAssignment.id == BundleAssignment.instance_id).where(
            ProgramAssignment.id == order.instance_id, ProgramAssignment.bot_id == bot.id,
            ProgramAssignment.program_id == bot.program_id, ProgramAssignment.ended_at.is_(None),
            CatalogItem.id == order.bundle_id, CatalogItem.program_id == ProgramAssignment.program_id,
            CatalogItem.publication_version == order.publication_version,
            *content.current_assignment_conditions()))


async def _grant(session, settings, bot, buyer, grant_id):
    grant = await session.get(BuyerGrant, grant_id)
    instance = await _instance(session, bot)
    if (not grant or not instance or grant.revoked_at is not None or grant.bot_id != bot.id
            or grant.instance_id != instance.id or grant.buyer_telegram_id != buyer
            or grant.is_test != (settings.payment_environment == "test")):
        return None
    order = await session.get(PaymentOrder, grant.order_id)
    if (not order or order.bot_id != grant.bot_id or order.instance_id != grant.instance_id
            or order.buyer_telegram_id != buyer or order.bundle_id != grant.bundle_id
            or order.publication_version != grant.publication_version or order.is_test != grant.is_test
            or not await _paid_sale(session, order)):
        return None
    bundle = await content.assigned_bundle(session, instance.id, grant.bundle_id)
    return grant if bundle and bundle.publication_version == grant.publication_version else None


async def _owned_grant(session, settings, bot, instance, buyer, bundle):
    identifier = await session.scalar(select(BuyerGrant.id).join(
        PaymentOrder, PaymentOrder.id == BuyerGrant.order_id).join(Sale, Sale.order_id == PaymentOrder.id).where(
            BuyerGrant.bot_id == bot.id, BuyerGrant.instance_id == instance.id,
            BuyerGrant.buyer_telegram_id == buyer, BuyerGrant.bundle_id == bundle.id,
            BuyerGrant.publication_version == bundle.publication_version,
            BuyerGrant.is_test.is_(settings.payment_environment == "test"), BuyerGrant.revoked_at.is_(None),
            PaymentOrder.status == "paid", Sale.status == "confirmed")
        .order_by(BuyerGrant.id.desc()).limit(1))
    return await _grant(session, settings, bot, buyer, identifier) if identifier else None


async def media_for_delivery(session, settings, bot, chat_id, payload) -> Media | None:
    if (type(chat_id) is not int or not 0 < chat_id <= 2**63 - 1 or type(payload.get("chat_id")) is not int
            or payload["chat_id"] != chat_id
            or type(payload.get("grant_id")) is not int or not 0 < payload["grant_id"] <= 2**31 - 1
            or not isinstance(payload.get("media_id"), str) or len(payload["media_id"]) != 36):
        return None
    grant = await _grant(session, settings, bot, chat_id, payload["grant_id"])
    if not grant:
        return None
    membership = await session.scalar(select(BundleMedia.media_id).where(
        BundleMedia.catalog_item_id == grant.bundle_id, BundleMedia.media_id == payload["media_id"]))
    if not membership:
        any_media = await session.scalar(select(BundleMedia.media_id).where(
            BundleMedia.catalog_item_id == grant.bundle_id).limit(1))
        bundle = await session.get(CatalogItem, grant.bundle_id)
        if any_media or not bundle or bundle.media_id != payload["media_id"]:
            return None
    return await session.get(Media, payload["media_id"])


async def _deliver(session, settings, keyring, bot, buyer, grant_id, page=0):
    grant = await _grant(session, settings, bot, buyer, grant_id)
    if not grant:
        return False
    ids = list(await session.scalars(select(BundleMedia.media_id).where(
        BundleMedia.catalog_item_id == grant.bundle_id).order_by(BundleMedia.position)
        .offset(page * MEDIA_PAGE_SIZE).limit(MEDIA_PAGE_SIZE + 1)))
    if not ids and page == 0:
        bundle = await session.get(CatalogItem, grant.bundle_id)
        ids = [bundle.media_id]
    for media_id in ids[:MEDIA_PAGE_SIZE]:
        payments.enqueue(session, keyring, bot.id, buyer, "sendVideoNote",
                         {"chat_id": buyer, "media_id": media_id, "grant_id": grant.id})
    if len(ids) > MEDIA_PAGE_SIZE:
        _send(session, keyring, bot.id, buyer, "В комплекте есть ещё кружки.", {"inline_keyboard": [
            [_button("Ещё кружки", f"buyer:deliver:{grant.id}:{page + 1}")],
            [_button("Мои покупки", "buyer:purchases")],
        ]})
    return bool(ids)


async def handle(session, settings, keyring, event, update) -> bool:
    callback = update.get("callback_query") or {}
    if not isinstance(callback, dict):
        return False
    message = callback.get("message") or update.get("message") or {}
    if not isinstance(message, dict):
        return False
    sender = callback.get("from") or message.get("from") or {}
    chat = message.get("chat") or {}
    if not isinstance(sender, dict) or not isinstance(chat, dict):
        return False
    buyer = sender.get("id")
    if (type(buyer) is not int or not 0 < buyer <= 2**63 - 1 or type(chat.get("id")) is not int
            or chat.get("type") != "private" or chat["id"] != buyer or event.actor_telegram_id != buyer
            or event.source_key != f"client:{event.bot_id}"):
        return False
    bot = await session.get(ManagedBot, event.bot_id) if event.bot_id else None
    instance = await _instance(session, bot)
    if not instance:
        return False
    data = callback.get("data")
    text = str(message.get("text") or "").strip()
    words = text.split(maxsplit=1) if not callback else []
    command = words[0].split("@", 1)[0] if words else ""
    argument = words[1].strip().lower() if len(words) == 2 else ""
    if callback:
        if not isinstance(data, str) or not data.startswith(("buyer:", "notice:")):
            return False
        if callback.get("id"):
            payments.enqueue(session, keyring, bot.id, buyer, "answerCallbackQuery",
                             {"callback_query_id": callback["id"]})
    else:
        data = {"/catalog": "buyer:catalog", "/purchases": "buyer:purchases", "/profile": "buyer:profile",
                "/faq": "buyer:faq", "/support": "buyer:support", "/terms": "buyer:terms"}.get(command, "")
    if (data in {"notice:off", "notice:on"} or command == "/stop"
            or command == "/notifications" and argument in {"", "on", "off"}):
        off = data == "notice:off" or command == "/stop" or command == "/notifications" and argument == "off"
        _send(session, keyring, bot.id, buyer,
              "Напоминания отключены. Покупки доступны в меню." if off else "Напоминания включены.", _menu())
        return True
    parts = data.split(":") if data else []
    action = parts[1] if len(parts) > 1 else "menu"
    if action in {"catalog", "purchases", "faq"}:
        page = _number(parts[2], maximum=10000) if len(parts) == 3 else 0
        if page is None or len(parts) > 3:
            _send(session, keyring, bot.id, buyer, "Страница недоступна.", _menu())
            return True
        if action == "catalog":
            rows = list(await session.scalars(select(CatalogItem).join(
                BundleAssignment, BundleAssignment.bundle_id == CatalogItem.id).where(
                    BundleAssignment.instance_id == instance.id, *content.current_assignment_conditions(),
                    CatalogItem.program_id == instance.program_id)
                .order_by(CatalogItem.sort_order, CatalogItem.id).offset(page * PAGE_SIZE).limit(PAGE_SIZE + 1)))
            text = "<b>Каталог</b>\n\n" + ("\n\n".join(
                f"<b>{html.escape(row.title[:80])}</b> · " +
                (f"{payments.usd(row.price_cents)} USD" if row.price_cents else "цена пока не задана")
                for row in rows[:PAGE_SIZE]) or "Опубликованных комплектов пока нет.")
            buttons = [[_button(row.title[:48], f"buyer:bundle:{row.id}")] for row in rows[:PAGE_SIZE]]
        elif action == "purchases":
            rows = list(await session.scalars(select(BuyerGrant).where(
                BuyerGrant.instance_id == instance.id, BuyerGrant.buyer_telegram_id == buyer,
                BuyerGrant.is_test.is_(settings.payment_environment == "test"), BuyerGrant.revoked_at.is_(None))
                .order_by(BuyerGrant.id.desc()).offset(page * PAGE_SIZE).limit(PAGE_SIZE + 1)))
            text = "<b>Мои покупки</b>\n\n" + ("Выберите покупку для выдачи доступных кружков." if rows else "Покупок в этом боте пока нет.")
            buttons = []
            for grant in rows[:PAGE_SIZE]:
                bundle = await session.get(CatalogItem, grant.bundle_id)
                buttons.append([_button(bundle.title[:48], f"buyer:deliver:{grant.id}")])
        else:
            rows = list(await session.scalars(select(Faq).order_by(Faq.id).offset(page).limit(2)))
            text = (f"<b>{html.escape(rows[0].question[:100])}</b>\n\n{html.escape(rows[0].answer[:400])}"
                    if rows else "Ответы FAQ пока не опубликованы.")
            buttons = []
        size = 1 if action == "faq" else PAGE_SIZE
        if len(rows) > size:
            buttons.append([_button("Далее", f"buyer:{action}:{page + 1}")])
        if page:
            buttons.append([_button("Назад", f"buyer:{action}:{page - 1}")])
        buttons.extend(_menu()["inline_keyboard"])
        _send(session, keyring, bot.id, buyer, text, {"inline_keyboard": buttons})
    elif action == "bundle" and len(parts) == 3:
        bundle_id = _number(parts[2])
        bundle = await content.assigned_bundle(session, instance.id, bundle_id) if bundle_id else None
        if not bundle:
            _send(session, keyring, bot.id, buyer, "Комплект недоступен.", _menu())
        else:
            owned = await _owned_grant(session, settings, bot, instance, buyer, bundle)
            can_pay = payments.enabled(settings, "crypto_pay")
            buttons = []
            if owned:
                buttons = [[_button("Открыть покупку", f"buyer:deliver:{owned.id}")]]
            elif can_pay and bundle.price_cents:
                buttons = [[_button("Crypto Pay", f"buyer:buy:crypto_pay:{bundle.id}")]]
            value = f"<b>{html.escape(bundle.title[:100])}</b>\n\n{html.escape(bundle.description[:400])}\n\n"
            value += ("Комплект уже куплен." if owned else f"Цена комплекта: {payments.usd(bundle.price_cents)} USD."
                      if bundle.price_cents else "Цена пока не задана; покупка недоступна.")
            if not owned and not can_pay:
                value += "\nПриём оплаты пока не настроен."
            buttons.append([_button("Каталог", "buyer:catalog")])
            _send(session, keyring, bot.id, buyer, value, {"inline_keyboard": buttons})
    elif action == "buy" and len(parts) == 4:
        bundle_id = _number(parts[3])
        if parts[2] != "crypto_pay" or not bundle_id:
            _send(session, keyring, bot.id, buyer, "Способ оплаты недоступен.", _menu())
        else:
            # Serialize entitlement/order checks with create_order and lifecycle changes on this bot.
            await session.execute(sql_text("SET LOCAL lock_timeout='2s'"))
            await session.refresh(bot, with_for_update=True)
            instance = await _instance(session, bot)
            if not instance:
                return False
            bundle = await content.assigned_bundle(session, instance.id, bundle_id)
            if not bundle:
                _send(session, keyring, bot.id, buyer, "Комплект сейчас недоступен для покупки.", _menu())
                return True
            owned = await _owned_grant(session, settings, bot, instance, buyer, bundle)
            if owned:
                await _deliver(session, settings, keyring, bot, buyer, owned.id)
                _send(session, keyring, bot.id, buyer, "Комплект уже куплен. Покупка доступна в «Мои покупки».", _menu())
                return True
            # Local expiry cannot resolve an ambiguous provider outcome: reconciliation owns terminal status.
            previous = await session.scalar(select(PaymentOrder).where(
                PaymentOrder.bot_id == bot.id, PaymentOrder.instance_id == instance.id,
                PaymentOrder.buyer_telegram_id == buyer, PaymentOrder.bundle_id == bundle.id,
                PaymentOrder.publication_version == bundle.publication_version,
                PaymentOrder.is_test.is_(settings.payment_environment == "test"), PaymentOrder.provider == "crypto_pay",
                (PaymentOrder.status.in_(("queued", "pending", "creating", "invoice_unknown"))
                 | ((PaymentOrder.status == "paid") & ~select(BuyerGrant.id).where(
                     BuyerGrant.order_id == PaymentOrder.id, BuyerGrant.revoked_at.is_not(None)).exists())))
                .order_by(PaymentOrder.created_at.desc(), PaymentOrder.id).limit(1))
            if previous and previous.status == "paid":
                value = ("Оплата подтверждена. Выдача готовится; откройте «Мои покупки»."
                         if await _paid_sale(session, previous) else "Состояние оплаты требует проверки. Обратитесь в поддержку.")
                _send(session, keyring, bot.id, buyer, value, _menu())
                return True
            try:
                order = previous or await payments.create_order(session, bot_id=bot.id, buyer_telegram_id=buyer,
                    bundle_id=bundle_id, provider=parts[2], settings=settings,
                    idempotency_key=f"buyer:{instance.id}:{event.update_id}",
                    buyer_username=str(sender.get("username") or ""))
            except HTTPException as exc:
                _send(session, keyring, bot.id, buyer, html.escape(str(exc.detail)), _menu())
            else:
                _send(session, keyring, bot.id, buyer, "Счёт готовится. Откройте его по кнопке ниже.",
                      {"inline_keyboard": [[_button("Открыть счёт", f"pay:{order.id}")]]})
    elif action == "deliver" and len(parts) in {3, 4}:
        grant_id = _number(parts[2])
        page = _number(parts[3], maximum=10000) if len(parts) == 4 else 0
        if not grant_id or page is None or not await _deliver(session, settings, keyring, bot, buyer, grant_id, page):
            _send(session, keyring, bot.id, buyer, "Покупка недоступна для выдачи. Обратитесь в поддержку.", _menu())
    elif action == "profile":
        count = await session.scalar(select(func.count(BuyerGrant.id)).where(
            BuyerGrant.instance_id == instance.id, BuyerGrant.buyer_telegram_id == buyer,
            BuyerGrant.is_test.is_(settings.payment_environment == "test"), BuyerGrant.revoked_at.is_(None)))
        _send(session, keyring, bot.id, buyer,
              f"<b>Профиль</b>\n\nВаш Telegram ID: {buyer}\nПокупок в этом боте: {count}\n"
              "Кошелёк и пакеты просмотров пока недоступны. Покупаются целые комплекты.", _menu())
    elif action in {"support", "terms"}:
        value = ("Поддержка: @" + html.escape(settings.payment_support_username.lstrip("@"))
                 if settings.payment_support_username else "Контакт поддержки пока не настроен.")
        if settings.payment_terms_url:
            value += f'\n<a href="{html.escape(settings.payment_terms_url, quote=True)}">Условия покупки</a>'
        _send(session, keyring, bot.id, buyer, value, _menu())
    else:
        _send(session, keyring, bot.id, buyer,
              "<b>Кружки</b>\n\nВыберите комплект в каталоге или откройте свои покупки.", _menu())
    return True


async def tick(sessions, settings, keyring) -> bool:
    async with sessions() as session, session.begin():
        event = await session.scalar(select(PaymentDomainEvent).where(PaymentDomainEvent.status == "pending")
            .order_by(PaymentDomainEvent.id).limit(1).with_for_update(skip_locked=True))
        if not event:
            return False
        order = await session.scalar(select(PaymentOrder).where(PaymentOrder.id == event.order_id).with_for_update())
        grant = await session.scalar(select(BuyerGrant).where(BuyerGrant.order_id == event.order_id).with_for_update())
        if event.kind == "purchase_refunded":
            sale = await session.scalar(select(Sale).where(
                Sale.id == event.sale_id, Sale.order_id == event.order_id, Sale.status == "refunded"))
            if order and order.status == "refunded" and sale and grant and grant.revoked_at is None:
                grant.revoked_at = utcnow()
            elif not order or order.status != "refunded" or not sale:
                await content.notify(session, f"buyer-delivery:{event.order_id}", "financial_buyer_delivery_attention",
                                     "Возврат покупки требует проверки.", {"order_id": event.order_id})
        elif event.kind == "purchase_confirmed":
            sale = await _paid_sale(session, order)
            bot = await session.get(ManagedBot, order.bot_id) if order else None
            bundle = await _settlement_bundle(session, order, bot) if order else None
            if order and order.status == "refunded":
                if grant and grant.revoked_at is None:
                    grant.revoked_at = utcnow()
            elif (not sale or sale.id != event.sale_id or not bundle
                    or bundle.publication_version != order.publication_version
                    or order.is_test != (settings.payment_environment == "test")):
                await content.notify(session, f"buyer-delivery:{event.order_id}", "financial_buyer_delivery_attention",
                    "Оплата сохранена; выдача комплекта требует проверки.",
                    {"order_id": event.order_id, "bot_id": order.bot_id if order else None})
            elif not grant:
                identifier = await session.scalar(insert(BuyerGrant).values(
                    order_id=order.id, bot_id=order.bot_id, instance_id=order.instance_id,
                    buyer_telegram_id=order.buyer_telegram_id, bundle_id=order.bundle_id,
                    publication_version=order.publication_version, is_test=order.is_test)
                    .on_conflict_do_nothing(index_elements=[BuyerGrant.order_id]).returning(BuyerGrant.id))
                if identifier and bot.status == "active":
                    _send(session, keyring, bot.id, order.buyer_telegram_id,
                          "Покупка подтверждена. Ваш комплект доступен в «Мои покупки».", _menu())
                    await _deliver(session, settings, keyring, bot, order.buyer_telegram_id, identifier)
        else:
            await content.notify(session, f"buyer-delivery:{event.order_id}", "financial_buyer_delivery_attention",
                                 "Событие покупки требует проверки.", {"order_id": event.order_id})
        event.status = "done"
        return True
