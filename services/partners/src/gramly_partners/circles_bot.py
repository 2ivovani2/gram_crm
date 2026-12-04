"""Private storefront interactions, serialized on the customer's row."""
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from html import escape
from json import dumps, loads
from re import compile as regex
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select
from sqlalchemy import update as sql_update
from sqlalchemy.dialects.postgresql import insert

from .circles_gateways import (
    CARD_MINIMUM_CENTS,
    CARD_MINIMUM_NOTICE,
    USD_MINIMUM_CENTS,
    USD_MINIMUM_METHODS,
    USD_MINIMUM_NOTICE,
)
from .circles_gateways import METHODS as CASH_METHODS
from .circles_models import (
    Author,
    AuthorAccess,
    Clip,
    ClipAccess,
    Customer,
    NoticeConfig,
    Order,
    Pack,
    Task,
    TaskClaim,
)
from .circles_screen import IN_PROGRESS, enqueue_screen, version_markup
from .circles_text import render_text, render_value
from .circles_ui import (
    LEGAL_DOCUMENTS,
    MENU_ACTIONS,
    emoji,
    invoice_message,
    legal_document_links,
    markup,
    menu,
)
from .interface_transport import active_orders
from .models import IdempotencyRecord, Outbox, utcnow
from .owner_ui import cleanup_input
from .payments import enabled, enqueue, usd

MOSCOW = ZoneInfo("Europe/Moscow")
KINDS = {"views": "просмотров", "reveals": "раскрытий"}
PAGE = 10
IDLE_NOTICE_MINUTES = 2


def number(value: str) -> int:
    return int(value) if value.isascii() and value.isdigit() and len(value) <= 18 else 0


def send(session, keyring, buyer, text, rows=(), *, welcome=False, direct=False, protect=False, random_enabled=False):
    payload = {"chat_id": buyer, "text": text, "parse_mode": "HTML"}
    if any(url in text for _, url in LEGAL_DOCUMENTS.values()):
        payload["link_preview_options"] = {"is_disabled": True}
    if welcome:
        settings = session.info.get("transport_settings")
        payload["reply_markup"] = menu(direct=direct, random_enabled=random_enabled,
            tasks_enabled=bool(settings and settings.circles_tasks_enabled),
            referrals_enabled=bool(settings and (settings.circles_referrals_enabled or settings.circles_referrals_started_at)))
        if session.info.get("active_promotion"):
            payload["reply_markup"]["inline_keyboard"].insert(1, markup([[("Новогодняя акция · анкета + подарок", "promotion", "purchases", "primary")]])["inline_keyboard"][0])
    else:
        payload["reply_markup"] = markup(rows, navigation=True)
    if protect:
        payload["protect_content"] = True
    enqueue_screen(session, keyring, buyer, "sendMessage", payload)


def notice_hours(interval=4):
    return (18,) if interval is None else tuple(range(10, 10 + 4 * interval, interval))


def next_scheduled_notice(at: datetime, interval=4) -> datetime:
    local = at.astimezone(MOSCOW)
    hours = notice_hours(interval)
    for hour in hours:
        slot = local.replace(hour=hour, minute=0, second=0, microsecond=0)
        if slot > local:
            return slot.astimezone(UTC)
    return (local.replace(hour=hours[0], minute=0, second=0, microsecond=0)
            + timedelta(days=1)).astimezone(UTC)


def visible():
    return (Clip.published_at.is_not(None), Clip.archived_at.is_(None), Author.published.is_(True))


async def customer(session, actor, is_test, at, ref, *, keyring, direct=False, interval=4):
    ident = actor["id"]
    inviter = None
    if ref.startswith("ref_") and (inviter_id := number(ref[4:])):
        inviter = await session.scalar(select(Customer.id).where(Customer.id == inviter_id,
            Customer.is_test == is_test, Customer.telegram_id != ident))
    transport = session.info.get("transport_settings")
    created = await session.scalar(insert(Customer).values(telegram_id=ident, is_test=is_test,
        interface_bot_id=transport.interface_bot_id if transport else None,
        inviter_id=inviter, last_activity_at=at, opted_in=direct,
        trial_remaining=(1 if transport and transport.circles_trial_enabled else 2) if direct else 0,
        screen={"reply_keyboard_removed": True}).on_conflict_do_nothing(
        index_elements=[Customer.telegram_id, Customer.is_test]).returning(Customer.id))
    user = (await session.scalars(select(Customer).where(Customer.telegram_id == ident,
        Customer.is_test == is_test).with_for_update())).one()
    if created is not None:
        if inviter and transport and transport.circles_referrals_enabled:
            from .circles_referral_models import ReferralParticipant
            from .circles_referrals import entry, notify
            session.add(ReferralParticipant(customer_id=user.id, inviter_id=inviter, is_test=is_test, joined_at=at))
            await entry(session, key=f"joined:{user.id}", is_test=is_test, kind="joined", customer_id=user.id, metrics={"invited": 1})
            inviter_user = await session.get(Customer, inviter)
            if inviter_user.opted_in and not inviter_user.delivery_blocked:
                notify(session, transport, keyring, inviter_user, "У вас новый реферал",
                    "По вашей ссылке зарегистрировался новый пользователь.\n\n"
                    "С его подтверждённых покупок вам начисляется <b>80%</b>. "
                    "Подробности — в реферальном разделе.")
        if transport is not None:
            from .circles_models import CustomerBotState
            session.add(CustomerBotState(customer_id=user.id, interface_bot_id=transport.interface_bot_id,
                                         started_at=at, snapshot={}))
        from .circles_analytics import stage
        stage(session, user, "new", at=at)
        if direct and transport and transport.circles_trial_enabled:
            stage(session, user, "trial_policy", at=at)
            if transport.circles_conversion_enabled:
                stage(session, user, "conversion_v2", at=at)
    settings = session.info.get("transport_settings")
    if settings is not None:
        from .interface_transport import activate
        await activate(session, settings, user, at)
        if settings.circles_campaigns_enabled:
            user.opted_in = True
    if at >= user.last_activity_at:
        user.last_activity_at = at
        user.delivery_blocked = False
        user.notice_revision += 1
        if user.opted_in:
            user.idle_due = at + timedelta(minutes=30 if settings.circles_conversion_enabled else IDLE_NOTICE_MINUTES)
            next_notice = next_scheduled_notice(at, interval if direct else None)
            if user.daily_due is None or next_notice < user.daily_due:
                user.daily_due = next_notice
        user.username = str(actor.get("username") or "")[:64]
        user.name = " ".join(str(actor.get(key) or "") for key in ("first_name", "last_name")).strip()[:160]
        day = at.astimezone(MOSCOW).date()
        if user.visit_day is None or day > user.visit_day:
            user.streak = user.streak + 1 if user.visit_day == day - timedelta(days=1) else 1
            user.visit_day = day
    return user


def price_label(amount, *, stars):
    return f"{amount} Stars" if stars else f"{usd(amount)} USD"


METHODS = {"stars": ("Telegram Stars", "stars"), "crypto": ("Crypto Pay", "purchases"), **CASH_METHODS}


def method_rows(session, kind, target, prices):
    from gramly_gateways.runtime import available as cash_available

    from .circles_payments import stars_enabled
    settings = session.info["circles_screen"]["settings"]
    cash_usd = prices.get("cash_usd", bool(prices.get("crypto") and prices["crypto"] >= USD_MINIMUM_CENTS))
    available = {"stars": settings.circles_stars_offers_enabled and stars_enabled(settings) and bool(prices["stars"]),
                 "crypto": settings.circles_direct_checkout_enabled and enabled(settings, "crypto_pay") and bool(prices["crypto"]),
                 **{method: cash_available(settings, method) and bool(
                     prices.get("rub") if method in {"sbp", "card"} else cash_usd) for method in CASH_METHODS}}
    methods = {"sbp": METHODS["sbp"], **METHODS} if settings.circles_conversion_enabled else METHODS
    return [[(label, f"method:{kind}:{method}:{target}", icon, "primary")]
            for method, (label, icon) in methods.items() if available[method]]


async def shop(session, keyring, user, kind, page=0, note="", *, direct=False, stars=False, method=None):
    balance = user.views if kind == "views" else user.reveals
    title = "Просмотры кружков" if direct else "Магазин"
    balance_label = "Мои просмотры" if direct else "Просмотров кружков" if kind == "views" else "Раскрытий авторов"
    text = f"{emoji('shop')} <b>{title}</b>\n\n{emoji('balance')} {balance_label}: <b>{balance}</b>"
    if direct and session.info["circles_screen"]["settings"].circles_conversion_enabled:
        text += "\n\nОдин просмотр открывает один кружок. Открытый за просмотр кружок можно пересматривать из «Мои кружки»."
    if note:
        text += f"\n{escape(note)}"
    if direct and method is None:
        from .circles_analytics import stage
        stage(session, user, "shop")
        counts = (await session.execute(select(func.count(Pack.stars_price), func.count(Pack.price_cents), func.count(Pack.rub_price_cents),
            func.count().filter(Pack.price_cents >= USD_MINIMUM_CENTS))
            .where(Pack.published, Pack.kind == kind))).one()
        rows = method_rows(session, kind, 0, {"stars": counts[0], "crypto": counts[1], "rub": counts[2], "cash_usd": counts[3]})
        send(session, keyring, user.telegram_id, f"{text}\n\nВыберите способ оплаты.\n{legal_document_links()}", rows)
        return
    method = method or ("stars" if stars else "crypto")
    stars = method == "stars"
    price = (Pack.rub_price_cents if method in {"sbp", "card"} else Pack.price_cents
             if method in {"crypto", "stripe", "cashcrypto"} else Pack.stars_price)
    if direct:
        choices = method_rows(session, kind, 0, {"stars": True, "crypto": True, "rub": True, "cash_usd": True})
        if not any(button[1] == f"method:{kind}:{method}:0" for row in choices for button in row):
            await shop(session, keyring, user, kind, direct=True, note="Этот способ оплаты пока недоступен.")
            return
    query = select(Pack, price).where(Pack.published, Pack.kind == kind, price.is_not(None))
    if method in USD_MINIMUM_METHODS:
        query = query.where(price >= USD_MINIMUM_CENTS)
    elif method == "card":
        query = query.where(price >= CARD_MINIMUM_CENTS)
    packs = list(await session.execute(query.order_by(Pack.units).offset(page * PAGE).limit(PAGE + 1)))
    if direct and packs:
        from .circles_analytics import stage
        stage(session, user, "method", method=method)
    offers, rows = [], []
    for pack, amount in packs[:PAGE]:
        label = f"{pack.units} {KINDS[kind]}"
        quote = f"{usd(amount)} ₽" if method in {"sbp", "card"} else price_label(amount, stars=stars)
        discount = {(150, 24000): 20, (500, 60000): 40, (900, 108000): 40}.get(
            (pack.units, pack.rub_price_cents)) if kind == "views" else None
        if discount:
            quote += f" · −{discount}%"
        offers.append(f"{label} · {quote}")
        if method in CASH_METHODS:
            from .circles_gateways import button
            target = button(method, kind, pack.id, (amount, "RUB" if method in {"sbp", "card"} else "USD",
                                                  {"kind": kind, "units": pack.units}))
        else:
            target = f"buy:{pack.id}:{pack_attempt(amount, stars=stars) if direct else uuid4().hex}"
        rows.append([(f"{label} · {quote}", target, METHODS[method][1], "success")])
    rows.extend(pager(f"method:{kind}:{method}" if direct else f"shop:{kind}", page, len(packs)))
    if direct:
        rows.append([("Другой способ оплаты", f"shop:{kind}:0", "shop", None)])
    else:
        rows.append([
            ("Просмотры", "shop:views:0", "video", "primary" if kind == "views" else None),
            ("Узнать автора", "shop:reveals:0", "authors", "primary" if kind == "reveals" else None),
        ])
    listing = "\n".join(f"• <b>{label}</b>" for label in offers) if offers else "Пакеты пока не опубликованы."
    detail = ("Выберите пакет." if direct and packs else USD_MINIMUM_NOTICE
              if method in USD_MINIMUM_METHODS and not packs else CARD_MINIMUM_NOTICE
              if method == "card" and not packs else listing)
    if method == "card" and packs:
        detail += "\nОплата картой РФ — от 50.00 ₽."
    support = "\nК цене добавляется комиссия платёжного сервиса. Итог — на странице оплаты." if method in CASH_METHODS else ""
    send(session, keyring, user.telegram_id,
         f"{text}\n\nОплата через {METHODS[method][0]}.\n{detail}{support}\n{legal_document_links()}", rows)


def pager(route, page, count):
    return ([[("Назад", f"{route}:{page - 1}")]] if page else []) + (
        [[("Далее", f"{route}:{page + 1}")]] if count > PAGE and page < 999 else [])


async def view(session, keyring, user, clip_id=None, *, author_id=None, direct=False, stars=False, after_id=None):
    access = await session.get(ClipAccess, (user.id, clip_id)) if clip_id else None
    if access is not None and access.access_kind == "trial":
        access = None
    settings = session.info.get("transport_settings")
    if direct and settings and not settings.circles_trial_enabled and user.trial_remaining and not access:
        from .circles_trial import rank_key
        from .maintenance import ReportSnapshot
        # Prepared ranking marks the rollout: an old flag must never create a permanent free grant.
        if await session.get(ReportSnapshot, rank_key(user.is_test)):
            send(session, keyring, user.telegram_id, "Пробный кружок временно недоступен. Попробуйте позже.")
            return
    single_trial = bool(direct and settings and settings.circles_trial_enabled and user.trial_remaining and not access)
    if single_trial:
        if settings.circles_trial_paused:
            send(session, keyring, user.telegram_id, "Пробный кружок временно недоступен. Попробуйте позже.")
            return
        from .circles_trial import best_clip
        active_trial = await session.scalar(select(Outbox.id).join(ClipAccess, ClipAccess.trial_outbox_id == Outbox.id).where(
            ClipAccess.customer_id == user.id, ClipAccess.access_kind == "trial",
            ClipAccess.trial_delivered_at.is_(None), ClipAccess.trial_restored.is_(False), Outbox.status.in_(("pending", "processing", "unknown"))).limit(1))
        if active_trial:
            return
        target = await session.get(Clip, clip_id) if clip_id else None
        selected = await best_clip(session, user, author_id or (target.author_id if target else None))
        if selected is None:
            send(session, keyring, user.telegram_id, "Пробный кружок пока недоступен. Попробуйте позже или выберите другую анкету.",
                 [[("Другие анкеты", "authors:0")]])
            return
        clip_id = selected.id
    query = select(Clip).join(Author)
    if access is None:
        query = query.where(*visible())
    if author_id is not None:
        query = query.where(Clip.author_id == author_id)
    if clip_id:
        query = query.where(Clip.id == clip_id)
    else:
        query = query.where(~select(ClipAccess.clip_id).where(
            ClipAccess.clip_id == Clip.id, ClipAccess.customer_id == user.id,
            ClipAccess.access_kind == "permanent").exists())
        if author_id is None and user.gender != "all":
            query = query.where(Author.gender == user.gender)
        if after_id and (previous := await session.get(Clip, after_id)):
            later_clip = or_(Clip.sort_order > previous.sort_order,
                and_(Clip.sort_order == previous.sort_order, Clip.id > previous.id))
            query = query.where(later_clip if author_id is not None else or_(Author.id < previous.author_id,
                and_(Author.id == previous.author_id, later_clip)))
        query = query.order_by(Author.id.desc(), Clip.sort_order, Clip.id)
    clip = await session.scalar(query.limit(1))
    if not clip:
        from .circles_analytics import stage
        stage(session, user, "empty")
        send(session, keyring, user.telegram_id, "Новых кружков по этому фильтру пока нет.",
             [[("История просмотров", "history:0")]])
        return
    if not access:
        if direct and user.trial_remaining:
            user.trial_remaining -= 1
            from .circles_analytics import stage
            stage(session, user, "trial", clip_id=clip.id)
            if user.trial_remaining == 0:
                stage(session, user, "trial_exhausted")
        elif user.views:
            user.views -= 1
        else:
            await shop(session, keyring, user, "views",
                       note="Пробный кружок использован. У вас закончились просмотры. Приобретите ещё, чтобы продолжить.", direct=direct, stars=stars)
            return
        user.qualified_at = user.qualified_at or utcnow()
        access = await session.get(ClipAccess, (user.id, clip.id))
        if access is None:
            access = ClipAccess(customer_id=user.id, clip_id=clip.id)
            session.add(access)
        access.access_kind = "trial" if single_trial else "permanent"
        if single_trial:
            access.trial_restored = False
        await session.flush()
    from .circles_analytics import stage
    stage(session, user, "view", clip_id=clip.id, author_id=clip.author_id)
    enqueue_screen(session, keyring, user.telegram_id, "sendVideoNote", {
        "chat_id": user.telegram_id, "circles_clip_id": clip.id, "customer_id": user.id,
        "reply_markup": {"inline_keyboard": []} if single_trial else await clip_markup(session, user, clip, access.reaction, direct=direct),
    })
    if single_trial:
        await session.flush()
        access.trial_outbox_id = session.info["circles_screen"]["row"].id


async def clip_markup(session, user, clip, reaction, *, direct=False):
    counts = dict((await session.execute(select(ClipAccess.reaction, func.count()).where(
        ClipAccess.clip_id == clip.id, ClipAccess.reaction != 0).group_by(ClipAccess.reaction))).all())
    author_access = await session.get(AuthorAccess, (user.id, clip.author_id))
    return markup([
        [(f"Нравится {counts.get(1, 0)}", f"like:{clip.id}", "like", "primary" if reaction == 1 else None),
         (f"Не нравится {counts.get(-1, 0)}", f"dislike:{clip.id}", "dislike", "primary" if reaction == -1 else None)],
        *([[("Контакт автора", f"offer:clip:{clip.id}", "authors", "primary")]] if direct else []),
        [("Анкета автора" if direct or author_access else "Узнать автора", f"author:{clip.author_id}",
          "authors" if author_access else "lock", None)],
        [("Кружки автора", f"more:{clip.author_id}")],
        [("Следующий кружок", "next", "next", "success")],
        *([[("Крутить ещё", "random", "random", "primary")]] if user.screen.get("random_clip") == clip.id else []),
    ], navigation=True)


PUBLIC_CONTACT = regex(r"(?i)(?:https?://)?(?:t\.me|telegram\.me)/[^\s]+|tg://[^\s]+|@[a-z][a-z0-9_]{4,31}")


def public_copy(value):
    return PUBLIC_CONTACT.sub("", value).strip()


def snapshot_title(row, field, default):
    source = getattr(row, field)
    title = public_copy(source) or default
    spans = (row.rich_text or {}).get(field) if title == source else None
    return {"title": title, **({"title_spans": spans} if spans else {})}


def formatted_title(snapshot):
    title = public_copy(snapshot["title"])
    return render_value(title or "Кружок", snapshot.get("title_spans", []) if title == snapshot["title"] else [])


def purchase_label(order):
    return order.purchase["title"] if order.purchase else f"{order.units} {KINDS[order.kind]}"


async def paid_target(session, user, kind, ident):
    if kind == "author":
        from .circles_promotion_models import PromotionGift
        gift = await session.scalar(select(PromotionGift).where(PromotionGift.customer_id == user.id,
            PromotionGift.author_id == ident, PromotionGift.purchase.is_not(None)).limit(1))
        if gift:
            return gift
    return await session.scalar(select(Order).where(Order.customer_id == user.id,
        Order.kind == kind, Order.target_id == ident, Order.status == "paid").limit(1))


async def sale_offer(session, kind, ident, *, stars=False, rubles=False, user=None):
    clip = await session.get(Clip, ident) if kind == "clip" else None
    if kind == "clip" and not clip:
        return None
    author = await session.get(Author, clip.author_id if clip else ident)
    if not author or not author.published or not author.resale_allowed or not author.telegram_username:
        return None
    product = clip or author
    price = product.rub_price_cents if rubles else product.stars_price if stars else product.price_cents
    if not price:
        return None
    query = select(Clip).join(Author).where(Clip.author_id == author.id, *visible())
    if clip:
        query = query.where(Clip.id == clip.id)
    clips = [{"id": item.id, **snapshot_title(item, "title", "Кружок")} for item in
             await session.scalars(query.order_by(Clip.id).limit(1001))]
    if not 0 < len(clips) <= 1000:
        return None
    offer = price, {**snapshot_title(clip or author, "title" if clip else "name", "Покупка"),
                    "author_id": author.id, "clips": clips}
    if user is not None:
        from .circles_promotions import attach
        return await attach(session, user, kind, offer)
    return offer


def offer_revision(price, purchase, *, stars=False):
    quote = ["XTR", price, purchase] if stars else [price, purchase]
    return sha256(dumps(quote, sort_keys=True).encode()).hexdigest()[:20]


async def active_target(session, user, kind, ident):
    return await session.scalar(select(Order).where(
        Order.customer_id == user.id, Order.kind == kind, Order.target_id == ident,
        Order.cancelled_at.is_(None),
        active_orders(session), Order.status.in_(("queued", "creating", "pending", "invoice_unknown", "review")),
        or_(Order.provider.in_(("crypto_pay", "hosted")), Order.expires_at > utcnow(), Order.status == "review"))
        .order_by(Order.created_at.desc()).limit(1))


async def show_offer(session, keyring, user, kind, ident, *, note="", page=0, stars=False, method=None):
    clip = await session.get(Clip, ident) if kind == "clip" else None
    author = await session.get(Author, clip.author_id if clip else ident) if clip or kind == "author" else None
    if not author:
        send(session, keyring, user.telegram_id, "Предложение недоступно.")
        return
    rows = [[("Анкета автора", f"author:{author.id}"), ("Следующий кружок", f"skip:{clip.id}")]] if clip else []
    access = clip and await session.get(ClipAccess, (user.id, ident))
    if access and access.access_kind == "trial":
        access = None
    if clip and (await paid_target(session, user, "clip", ident) or (
            access and await paid_target(session, user, "author", author.id))):
        if author.resale_allowed and author.telegram_username:
            send(session, keyring, user.telegram_id, f"Контакт автора: @{escape(author.telegram_username)}", rows, protect=True)
        return
    active = await active_target(session, user, kind, ident)
    from .circles_promotions import note as promotion_note
    product = clip or author
    title = render_text(author, "name", transform=public_copy)
    label = ("Открыть контакт автора" if access else "Купить кружок и контакт") if clip else "Открыть все кружки пользователя"
    if method is None:
        offer = active or await sale_offer(session, kind, ident, stars=bool(product.stars_price),
                                           rubles=not product.stars_price and not product.price_cents, user=user)
        if not offer:
            send(session, keyring, user.telegram_id, "Покупка пока недоступна.", rows)
            return
        from .circles_analytics import stage
        stage(session, user, "shop")
        snapshot = offer.purchase if isinstance(offer, Order) else offer[1]
        if snapshot.get("promotion"):
            stage(session, user, "promotion_offer", promotion_id=snapshot["promotion"]["id"], author_id=ident)
        choices = method_rows(session, kind, ident, {
            "stars": product.stars_price or (active.stars_amount if active and active.provider == "telegram_stars" else None),
            "crypto": product.price_cents or (active.price_cents if active and active.provider == "crypto_pay" else None),
            "rub": product.rub_price_cents})
        if active:
            note = f"У вас уже есть счёт через {'Telegram Stars' if active.provider == 'telegram_stars' else 'кассу' if active.provider == 'hosted' else 'Crypto Pay'}."
        send(session, keyring, user.telegram_id,
             f"<b>{title}</b>\n{label}{promotion_note(offer.purchase if isinstance(offer, Order) else offer[1])}\n{escape(note)}\n\nВыберите способ оплаты.\n{legal_document_links()}", [*choices, *rows])
        return
    if method in CASH_METHODS:
        from gramly_gateways.runtime import available

        from .circles_gateways import button, offer
        quote = await offer(session, kind, ident, method, user=user)
        settings = session.info["circles_screen"]["settings"]
        if not available(settings, method) or not quote:
            send(session, keyring, user.telegram_id, "Этот способ оплаты пока недоступен.", rows)
            return
        if method in USD_MINIMUM_METHODS and quote[0] < USD_MINIMUM_CENTS:
            send(session, keyring, user.telegram_id, USD_MINIMUM_NOTICE,
                 [[("Другой способ оплаты", f"offer:{kind}:{ident}", "shop", None)], *rows])
            return
        if method == "card" and quote[0] < CARD_MINIMUM_CENTS:
            send(session, keyring, user.telegram_id, CARD_MINIMUM_NOTICE,
                 [[("Другой способ оплаты", f"offer:{kind}:{ident}", "shop", None)], *rows])
            return
        from .circles_analytics import stage
        stage(session, user, "method", method=method)
        if quote[2].get("promotion"):
            stage(session, user, "promotion_method", method=method, promotion_id=quote[2]["promotion"]["id"])
        amount, currency, _ = quote
        send(session, keyring, user.telegram_id,
             f"<b>{title}</b>\n{label} · {usd(amount)} {currency}{promotion_note(quote[2])}\n\n"
             f"+ комиссия платёжного сервиса. Итоговая сумма — на странице оплаты.\n{legal_document_links()}",
             [[("Перейти к оплате", button(method, kind, ident, quote), METHODS[method][1], "success")],
              [("Другой способ оплаты", f"offer:{kind}:{ident}", "shop", None)], *rows])
        return
    stars = method == "stars"
    choices = method_rows(session, kind, ident, {"stars": True, "crypto": True})
    if not any(button[1] == f"method:{kind}:{method}:{ident}" for row in choices for button in row):
        await show_offer(session, keyring, user, kind, ident, note="Этот способ оплаты пока недоступен.")
        return
    offer = await sale_offer(session, kind, ident, stars=stars, user=user)
    if not offer:
        send(session, keyring, user.telegram_id, "Покупка пока недоступна.", rows)
        return
    price, purchase = offer
    from .circles_analytics import stage
    stage(session, user, "method", method=method)
    if purchase.get("promotion"):
        stage(session, user, "promotion_method", method=method, promotion_id=purchase["promotion"]["id"])
    detail = f"{label} · {price_label(price, stars=stars)}" + promotion_note(purchase)
    if stars:
        detail += "\n\nНажимая «Оплатить», вы принимаете условия покупки."
    rows.append([("Другой способ оплаты", f"offer:{kind}:{ident}", "shop", None)])
    send(session, keyring, user.telegram_id,
         f"{escape(note)}\n<b>{title}</b>\n{detail}\n\n{legal_document_links()}".lstrip(),
         [[(f"Оплатить · {price_label(price, stars=stars)}",
            f"pay:{kind}:{ident}:{'s' if stars else 'c'}{offer_revision(price, purchase, stars=stars)}", "stars" if stars else "purchases", "success")], *rows])


async def buy_direct(session, settings, keyring, user, kind, ident, ticket, *, request_key=None):
    from .circles_checkout import replace_open
    from .circles_payments import stars_enabled

    order = await active_target(session, user, kind, ident)
    if len(ticket) == 21 and ticket[0] in {"s", "c"}:
        stars, ticket = ticket[0] == "s", ticket[1:]
    elif order:
        stars = order.provider == "telegram_stars"
    else:
        quote = await sale_offer(session, kind, ident, stars=True)
        stars = bool(quote and offer_revision(*quote, stars=True) == ticket)
    method = "stars" if stars else "crypto"
    available = settings.circles_stars_offers_enabled and stars_enabled(settings) if stars else (
        settings.circles_direct_checkout_enabled and enabled(settings, "crypto_pay"))
    if not available:
        send(session, keyring, user.telegram_id, "Оплата пока недоступна.")
        return
    provider = "telegram_stars" if stars else "crypto_pay"
    scope = f"circles:direct-checkout:{settings.interface_bot_id}:{user.id}:{kind}:{ident}:{provider}"
    request = sha256(str(request_key or ticket).encode()).hexdigest()
    receipt = await session.get(IdempotencyRecord, (scope, request))
    if receipt:
        original = await session.get(Order, receipt.response["order_id"])
        if original.cancelled_at or original.status in {"paid", "refunded", "cancelled", "expired"}:
            send(session, keyring, user.telegram_id, "Этот счёт уже закрыт. Откройте магазин заново.")
        elif original.invoice_url:
            enqueue(session, keyring, None, user.telegram_id, "sendMessage", {"chat_id": user.telegram_id,
                **invoice_message(original.id, original.invoice_url, "Счёт на эту покупку уже готов.")})
        else:
            send(session, keyring, user.telegram_id, "Подготавливаем счёт. Ссылка появится здесь.")
        return
    offer = await sale_offer(session, kind, ident, stars=stars, user=user)
    if not offer or offer_revision(*offer, stars=stars) != ticket:
        await show_offer(session, keyring, user, kind, ident,
                         note="Предложение обновилось. Проверьте цену и состав.", method=method)
        return
    price, purchase = offer
    covered = await session.scalar(select(func.count()).select_from(ClipAccess).where(
        ClipAccess.customer_id == user.id, ClipAccess.access_kind == "permanent",
        ClipAccess.clip_id.in_([item["id"] for item in purchase["clips"]])))
    owned = covered == len(purchase["clips"])
    prior = await paid_target(session, user, kind, ident)
    if (prior and (kind == "clip" or owned)) or (kind == "clip" and owned and
           await paid_target(session, user, "author", purchase["author_id"])):
        send(session, keyring, user.telegram_id, "Уже куплено.", [[("Мои покупки", "purchases:0")]])
        return
    if not await replace_open(session, keyring, user):
        send(session, keyring, user.telegram_id, "Предыдущий платёж уже обрабатывается. Повторите действие через несколько секунд.")
        return
    order = Order(customer_id=user.id, kind=kind, target_id=ident, purchase=purchase,
                      units=len(purchase["clips"]), provider=provider, is_test=user.is_test,
                      price_cents=None if stars else price, stars_amount=price if stars else None,
                      expires_at=utcnow() + timedelta(seconds=settings.payment_invoice_ttl_seconds))
    session.add(order)
    await session.flush()
    from .circles_promotions import created
    await created(session, order)
    session.add(IdempotencyRecord(scope=scope, key=request, request_hash=ticket, response={"order_id": order.id}))
    send(session, keyring, user.telegram_id, "Подготавливаем счёт. Ссылка появится здесь.")


async def author_screen(session, keyring, user, author_id, *, reveal=False, page=None, direct=False, stars=False):
    author = await session.get(Author, author_id)
    access = await session.get(AuthorAccess, (user.id, author_id))
    if not author or not (author.published or access):
        send(session, keyring, user.telegram_id, "Анкета недоступна.")
        return
    if reveal and not access:
        if not user.reveals and direct:
            await show_offer(session, keyring, user, "author", author_id, stars=stars)
            return
        if not user.reveals:
            await shop(session, keyring, user, "reveals", note="Закончились раскрытия автора.")
            return
        user.reveals -= 1
        access = AuthorAccess(customer_id=user.id, author_id=author.id)
        session.add(access)
    if direct:
        paid = await paid_target(session, user, "author", author.id)
        photo_id = author.photo_id if author.resale_allowed else None
        field = "profile" if access else "teaser"
        content = render_text(author, field, transform=None if access else public_copy,
                              limit=380 if access and photo_id else None)
        body = f"<b>{render_text(author, 'name', transform=public_copy)}</b>\n{content}"
        if paid and author.resale_allowed and author.telegram_username:
            body += f"\nКонтакт: @{escape(author.telegram_username)}"
        rows = []
        if access and photo_id and len(author.profile) > 380:
            rows.append([("Полное описание", f"profiletext:{author.id}")])
        opened = set(await session.scalars(select(ClipAccess.clip_id).join(Clip).where(
            ClipAccess.customer_id == user.id, ClipAccess.access_kind == "permanent", Clip.author_id == author.id))) if paid else set()
        if offer := await sale_offer(session, "author", author.id, stars=bool(author.stars_price),
                                     rubles=not author.stars_price and not author.price_cents, user=user):
            if not paid or any(clip["id"] not in opened for clip in offer[1]["clips"]):
                from .circles_promotions import note as promotion_note
                body += promotion_note(offer[1])
                rows.append([("Анкета + подарок" if offer[1].get("promotion") else "Открыть все кружки пользователя", f"offer:author:{author.id}", "shop", "success")])
        if user.reveals and not access:
            rows.append([("Использовать старое раскрытие", f"reveal:{author.id}")])
        rows.append([("Кружки автора", f"more:{author.id}")])
        if page is not None:
            rows.append([("Следующий профиль", f"authors:{page}", "next", None)])
        author_card(session, keyring, user, body, rows, photo_id, author_id=author.id)
        return
    text = f"{emoji('authors')} <b>Анкета автора</b>\n\n"
    text += f"<b>{render_text(author, 'name', transform=public_copy)}</b>\n"
    text += render_text(author, "profile" if access else "teaser", transform=None if access else public_copy)
    rows = [] if access else [[("Узнать автора", f"reveal:{author.id}", "authors", "success")]]
    if not access:
        text += f"\n\n{emoji('info')} <i>Полная анкета стоит одно раскрытие.</i>"
    rows.append([("Кружки автора", f"more:{author.id}")])
    if page is not None:
        rows.append([("Следующий профиль", f"authors:{page}", "next", None)])
    send(session, keyring, user.telegram_id, text, rows)


def author_card(session, keyring, user, body, rows, photo_id=None, *, author_id=None):
    if photo_id is None:
        send(session, keyring, user.telegram_id, body, rows, protect=True)
        return
    enqueue_screen(session, keyring, user.telegram_id, "sendPhoto", {
        "chat_id": user.telegram_id, "caption": body, "parse_mode": "HTML",
        "reply_markup": markup(rows, navigation=True),
        "_circles_photo": photo_id, "_circles_author": author_id, "protect_content": True,
    })


async def browse_authors(session, keyring, user, page, *, direct=False, stars=False):
    if direct:
        query = select(Author).where(Author.published)
        if page:
            query = query.where(Author.id < page)
        author = await session.scalar(query.order_by(Author.id.desc()).limit(1))
        if author is None:
            author_card(session, keyring, user, "Анкеты закончились." if page else "Анкет пока нет.",
                        [[("Начать заново", "authors:0")]] if page else [])
        else:
            await author_screen(session, keyring, user, author.id, page=author.id, direct=True, stars=stars)
        return
    authors = list(await session.scalars(select(Author).where(Author.published)
        .order_by(Author.id.desc()).offset(page).limit(2)))
    if not authors:
        send(session, keyring, user.telegram_id, f"{emoji('authors')} <b>Анкеты</b>\n\nАнкет пока нет.")
        return
    next_page = page + 1 if len(authors) == 2 else 0 if page else None
    await author_screen(session, keyring, user, authors[0].id, page=next_page)


async def task_progress(session, user, task):
    if task.kind == "streak":
        return user.streak
    if task.kind == "clips":
        return await session.scalar(select(func.count()).select_from(ClipAccess).where(
            ClipAccess.customer_id == user.id, ClipAccess.access_kind == "permanent"))
    return await session.scalar(select(func.count()).select_from(Customer).where(
        Customer.inviter_id == user.id, Customer.qualified_at.is_not(None)))


async def claim_task(session, keyring, user, task_id):
    task = await session.get(Task, task_id)
    if not task or not task.published or not task.reward or await task_progress(session, user, task) < task.target:
        send(session, keyring, user.telegram_id, "Задание пока недоступно или не выполнено.")
        return
    inserted = await session.scalar(insert(TaskClaim).values(customer_id=user.id, task_id=task.id,
        reward_kind=task.reward_kind, reward=task.reward).on_conflict_do_nothing().returning(TaskClaim.task_id))
    if inserted is not None:
        setattr(user, task.reward_kind, getattr(user, task.reward_kind) + task.reward)
    send(session, keyring, user.telegram_id, "Награда начислена." if inserted else "Награда уже получена.")


def pack_attempt(amount, *, stars=False):
    nonce = uuid4().hex[:24]
    return ("s" + nonce[1:] if stars else nonce) + f"{amount:08x}"


async def buy(session, settings, keyring, user, pack_id, attempt):
    from .circles_checkout import replace_open
    from .circles_payments import stars_enabled

    stars = attempt.startswith("s")
    if len(attempt) != 32 or any(char not in "0123456789abcdef" for char in attempt.removeprefix("s")):
        return
    provider = "telegram_stars" if stars else "crypto_pay"
    scope = f"circles:checkout:{user.id}"
    receipt = await session.get(IdempotencyRecord, (scope, attempt))
    original = await session.get(Order, receipt.response["order_id"]) if receipt else None
    from .interface_transport import origin
    if original and origin(settings, original) != settings.interface_bot_id:
        send(session, keyring, user.telegram_id, "Этот счёт относится к прежнему боту. Откройте магазин заново.")
        return
    if original and (original.pack_id != pack_id or original.provider != provider):
        return
    if original and (original.cancelled_at is not None or original.status in {"paid", "cancelled", "expired", "review", "refunded"}
                     or stars and original.expires_at <= utcnow()):
        send(session, keyring, user.telegram_id, "Этот счёт уже обработан.", [[("Открыть магазин", "shop:views:0")]])
        return
    pack = await session.get(Pack, pack_id)
    checkout = (settings.circles_direct_checkout_enabled if settings.circles_direct_sales
                else settings.circles_checkout_enabled)
    amount = (pack.stars_price if stars else pack.price_cents) if pack else None
    available = stars_enabled(settings) if stars else checkout and enabled(settings, "crypto_pay")
    if stars and not settings.circles_stars_offers_enabled and not original:
        available = False
    if (not available or not pack or not pack.published or amount is None
            or (settings.circles_direct_sales and pack.kind != "views")):
        send(session, keyring, user.telegram_id, "Оплата этого пакета пока недоступна.")
        return
    if settings.circles_direct_sales and not original and int(attempt[-8:], 16) != amount:
        await shop(session, keyring, user, "views", note="Цена изменилась. Выберите пакет ещё раз.",
                   direct=True, method="stars" if stars else "crypto")
        return
    order = original
    if not order:
        if not await replace_open(session, keyring, user):
            send(session, keyring, user.telegram_id, "Предыдущий платёж уже обрабатывается. Повторите действие через несколько секунд.")
            return
        order = Order(customer_id=user.id, pack_id=pack.id, kind=pack.kind, units=pack.units, provider=provider,
            price_cents=None if stars else amount, stars_amount=amount if stars else None, is_test=user.is_test,
            expires_at=utcnow() + timedelta(seconds=settings.payment_invoice_ttl_seconds))
        session.add(order)
        await session.flush()
    if not receipt:
        session.add(IdempotencyRecord(scope=scope, key=attempt, request_hash=str(pack.id),
                                      response={"order_id": order.id}))
    if order.invoice_url and order.expires_at > utcnow() and order.status == "pending":
        enqueue(session, keyring, None, user.telegram_id, "sendMessage", {
            "chat_id": user.telegram_id, **invoice_message(order.id, order.invoice_url,
                f"К оплате: <b>{price_label(order.stars_amount if stars else order.price_cents, stars=stars)}</b>."),
        })
    else:
        send(session, keyring, user.telegram_id, "Подготавливаем или проверяем счёт. Ссылка появится здесь.")


async def list_screen(session, keyring, user, action, page):
    query = {
        "reveals": select(Author).join(AuthorAccess).where(AuthorAccess.customer_id == user.id)
                                .order_by(Author.id.desc()),
        "history": select(Clip).join(ClipAccess).where(ClipAccess.customer_id == user.id, ClipAccess.access_kind == "permanent")
                               .order_by(ClipAccess.accessed_at.desc(), Clip.id.desc()),
        "purchases": select(Order).where(Order.customer_id == user.id).order_by(Order.created_at.desc(), Order.id),
        "tasks": select(Task).where(Task.published).order_by(Task.id),
    }[action]
    items = list(await session.scalars(query.offset(page * PAGE).limit(PAGE + 1)))
    rows, lines = [], []
    if action == "purchases":
        rows.append([("Подарки по акции", "gifts:0", "purchases", None)])
    for item in items[:PAGE]:
        if action == "reveals":
            rows.append([(item.name[:48], f"author:{item.id}")])
        elif action == "history":
            rows.append([(f"Открыть кружок {page * PAGE + len(rows) + 1}", f"clip:{item.id}")])
        elif action == "purchases":
            stars = item.provider == "telegram_stars"
            status = item.status
            if item.cancelled_at and status not in {"paid", "refunded"}:
                status = "cancelled"
            if stars and status in {"queued", "pending"} and item.expires_at <= utcnow():
                status = "expired"
            state = {"paid": "Оплачен", "expired": "Истёк", "cancelled": "Отменён",
                     "pending": "Ожидает оплаты", "queued": "Счёт готовится", "refunded": "Возврат"}.get(status, "На проверке")
            amount = item.stars_amount if stars else item.price_cents
            label = ("Кружок и контакт автора" if item.kind == "clip" else
                     formatted_title(item.purchase) if item.purchase else escape(purchase_label(item)))
            display_price = (f"{usd(item.gateway_amount)} {item.gateway_currency}" if item.provider == "hosted" else price_label(amount, stars=stars))
            lines.append(f"{label} · {display_price} · {state}")
            if item.status == "paid" and item.purchase:
                button = "Открыть кружок" if item.kind == "clip" else item.purchase["title"][:52]
                rows.append([(button, f"bought:{item.id}")])
        else:
            claimed = await session.get(TaskClaim, (user.id, item.id))
            progress = min(item.target, await task_progress(session, user, item))
            if progress == item.target and not claimed:
                rows.append([(f"Получить · {item.title[:42]}", f"claim:{item.id}", "tasks", "primary")])
            else:
                rows.append([(item.title[:52], f"task:{item.id}", "tasks" if claimed else "lock", None)])
    title = {"reveals": "Открытые анкеты", "history": "История просмотров",
             "purchases": "Мои покупки", "tasks": "Задания"}[action]
    if action == "tasks":
        total = await session.scalar(select(func.count()).select_from(Task).where(Task.published))
        complete = await session.scalar(select(func.count()).select_from(TaskClaim).join(Task)
                                       .where(TaskClaim.customer_id == user.id, Task.published))
        title = f"{emoji('tasks')} {title} — выполнено {complete}/{total}"
    send(session, keyring, user.telegram_id, f"<b>{title}</b>" +
        ("\n\n" + "\n".join(lines) if lines else "\n\nЗдесь пока пусто." if not rows else ""),
        [*rows, *pager(action, page, len(items))])


async def handle(session, settings, keyring, event, update):
    session.info["transport_settings"] = settings
    session.info["circles_analytics_enabled"] = settings.circles_analytics_enabled
    session.info["circles_analytics_source"] = f"inbox:{getattr(event, 'id', None) or uuid4().hex}"
    callback = update.get("callback_query")
    message = ((callback or {}).get("message") if callback else update.get("message")) or {}
    actor = (callback or message).get("from") or {}
    chat = message.get("chat") or {}
    if (chat.get("type") != "private" or type(actor.get("id")) is not int
            or not 0 < actor["id"] < 2**63 or chat.get("id") != actor["id"]):
        return
    if not callback and (actor.get("is_bot") or message.get("successful_payment") or message.get("refunded_payment")):
        return
    message_text = str(message.get("text") or "").strip() if not message.get("forward_origin") else ""
    command, _, argument = message_text.partition(" ")
    command = command.partition("@")[0]
    raw = (callback or {}).get("data")
    callback_message_id = (message or {}).get("message_id") if callback else None
    if callback:
        enqueue(session, keyring, None, actor["id"], "answerCallbackQuery", {"callback_query_id": callback["id"], "_circles_received_at": event.created_at.isoformat()})
    version = ""
    legacy_action = MENU_ACTIONS.get(message_text.casefold())
    commands = {"/catalog": "feed", "/purchases": "purchases", "/paysupport": "support"}
    if callback:
        if not isinstance(raw, str) or not raw.startswith("circles:"):
            return
        route, _, version = raw.removeprefix("circles:").partition("~")
        action, *args = route.split(":")
    else:
        input_id = message.get("message_id")
        if type(input_id) is int and input_id > 0:
            cleanup_input(session, keyring, actor["id"], input_id)
        route = legacy_action or commands.get(command, "home")
        action, *args = route.split(":")
    direct = settings.circles_direct_sales
    notice_config = await session.get(NoticeConfig, 1) if direct else None
    interval = (notice_config.interval_hours if notice_config else 4) if direct else None
    user = await customer(session, actor, settings.payment_environment == "test", event.created_at,
                          argument.strip() if command == "/start" and not callback else "", keyring=keyring,
                          direct=direct, interval=interval)
    state = user.screen
    from .circles_referral_bot import input_route
    referral_input = await input_route(session, settings, keyring, user, message_text, callback, command)
    if referral_input:
        action, args = referral_input
    if (not callback and not legacy_action
            and not referral_input and command not in {"/start", "/menu", "/help", *commands, *LEGAL_DOCUMENTS}):
        return
    pending = state.get("pending", {})
    in_progress = bool(pending and await session.scalar(select(Outbox.status).where(
        Outbox.id == pending["id"])) in IN_PROGRESS)
    campaign_click = bool(callback and isinstance(raw, str) and raw.startswith("circles:campaign:"))
    if campaign_click:
        from .circles_campaigns import handle_click
        target = await handle_click(session, settings, user, callback, raw.removeprefix("circles:"))
        if target is None:
            return
        action, *args = target.split(":")
    if callback and version and not campaign_click:
        if (not state.get("message_id") or version != state.get("version")
                or callback_message_id != state["message_id"] or in_progress):
            return
    elif callback and not campaign_click and state.get("message_id") and action not in {"bought", "reminder", "notice", "random", "referrals", "refadmin", "cancelinvoice", "gift"}:
        # Old scheduled notifications could link directly to «Смотреть кружки».
        keyboard = (message or {}).get("reply_markup", {}).get("inline_keyboard")
        single_button = keyboard and len(keyboard) == 1 and len(keyboard[0]) == 1
        if (action != "next" or (message or {}).get("video_note") or not single_button
                or keyboard[0][0].get("callback_data") != "circles:next"):
            return
    if action == "notice":
        if args not in (["next"], ["reminder"], ["random"], ["profile"], ["views"], ["tasks"]):
            return
        action, args = ("shop", ["views", "0"]) if args == ["views"] else (args[0], [])
    if (in_progress and action == "next" and pending.get("action") == "next"
            and (not callback or message.get("video_note"))):
        return

    external = campaign_click or callback and not version and raw.removeprefix("circles:").split(":", 1)[0] in {"notice", "random", "bought", "reminder", "referrals", "refadmin", "cancelinvoice", "gift"}
    request = {"customer": user, "settings": settings,
               "force_send": bool(not callback and command == "/start" or external and callback_message_id != state.get("message_id"))}
    session.info["circles_screen"] = request
    if action != "claim" and user.screen.get("task_check_operation"):
        user.screen = {**user.screen, "task_check_operation": None}
    try:
        from .circles_promotions import active as active_promotion
        session.info["active_promotion"] = await active_promotion(session, settings) if direct else None
        await route_screen(session, settings, keyring, user, action, args, direct, interval,
                           actor, command, callback, callback_message_id, version)
        if row := request.get("row"):
            await session.flush()
            user.screen = {**user.screen, "pending": {"id": row.id, "action": action}}
            from .circles_analytics import stage
            stage(session, user, "active", at=event.created_at)
            tracked = {"author": "author"}
            if action in tracked:
                stage(session, user, tracked[action], clip_id=number(args[0]) if action in {"like", "dislike"} and args else 0)
    finally:
        session.info.pop("circles_screen", None)


async def route_screen(session, settings, keyring, user, action, args, direct, interval,
                       actor, command, callback, callback_message_id, version):
    stars = direct and settings.circles_stars_checkout_enabled
    value = number(args[0]) if args else 0
    if value > 2**31 - 1:
        return
    if action in {"menu", "close", "home", "randomcancel"}:
        user.screen = {**user.screen, "random_return": False, "random_confirm": None, "referral_input": None}
        action = "menu"
    if action == "cancelinvoice" and len(args) == 1:
        from .circles_checkout import cancel
        result = await cancel(session, keyring, user, args[0])
        detail = {"closed": "Счёт закрыт. Можно выбрать новый способ оплаты. Если платёж уже отправлен, его сверка продолжится.",
                  "paid": "Оплата уже подтверждена или обрабатывается. Покупка сохранена.",
                  "busy": "Платёж сейчас обрабатывается. Повторите отмену через несколько секунд."}.get(result, "Счёт недоступен или уже обрабатывается.")
        send(session, keyring, user.telegram_id, detail,
             [[("Выбрать способ оплаты", "shop:views:0", "shop", None)]])
    elif action.startswith("ref") or action == "invite" and (settings.circles_referrals_enabled or settings.circles_referrals_started_at):
        from .circles_referral_bot import route
        await route(session, settings, keyring, user, action, args)
    elif action in {"random", "spin"}:
        from .circles_random import open_random
        if action == "random" and not args or action == "spin" and len(args) == 1 and len(args[0]) == 32:
            await open_random(session, settings, keyring, user, args[0] if action == "spin" else None)
    elif action == "method" and len(args) == 3 and args[0] in {"views", "reveals", "clip", "author"} and args[1] in METHODS:
        target = number(args[2])
        if target > 2**31 - 1:
            return
        if args[0] in {"views", "reveals"}:
            await shop(session, keyring, user, "views" if direct else args[0], min(target, 999), direct=direct, method=args[1])
        elif direct and target:
            await show_offer(session, keyring, user, args[0], target, method=args[1])
    elif action == "cash" and len(args) == 4 and version:
        from .circles_gateways import CODES
        from .circles_gateways import KINDS as CASH_KINDS
        from .circles_gateways import buy as cash_buy
        code, kind_code, target, revision = args
        if code in CODES and kind_code in CASH_KINDS and target.isdecimal() and 0 < int(target) <= 2**31 - 1:
            await cash_buy(session, settings, keyring, user, CODES[code], CASH_KINDS[kind_code], int(target), revision,
                           request_key=f"screen:{version}:{code}:{kind_code}:{target}:{revision}")
    elif action == "notices" and settings.circles_campaigns_enabled:
        send(session, keyring, user.telegram_id,
             "<b>Уведомления включены</b>\n\n"
             "О новых заданиях и кружках сообщаем после публикации.\n\n"
             "Напоминания — после 30 минут бездействия, с интервалом не менее 4 часов "
             "и не больше 4 за 24 часа.")
    elif action == "notices" and args in (["on"], ["off"]):
        user.opted_in = args == ["on"]
        user.idle_due = user.last_activity_at + timedelta(minutes=30 if settings.circles_conversion_enabled else IDLE_NOTICE_MINUTES) if user.opted_in else None
        user.daily_due = next_scheduled_notice(utcnow(), interval) if user.opted_in else None
        if not user.opted_in:
            await session.execute(sql_update(Outbox).where(Outbox.circles_notice, Outbox.bot_id.is_(None),
                Outbox.chat_id == user.telegram_id, Outbox.status == "pending").values(
                status="cancelled", payload_ciphertext=keyring.encrypt("{}")))
        send(session, keyring, user.telegram_id, "Уведомления включены." if user.opted_in else "Уведомления отключены.")
    elif action == "notices":
        hours = ", ".join(f"{hour}:00" for hour in notice_hours(interval))
        send(session, keyring, user.telegram_id,
             ("<b>Уведомления</b>\n\nНовости заданий и кружков — до 4 сообщений за 24 часа, "
              "с интервалом не менее 4 часов.\n\n"
              "Можно отключить их в любой момент. Платёжные и реферальные уведомления приходят отдельно."
              if settings.circles_campaigns_enabled else
              "<b>Уведомления</b>\n\nОдно напоминание через 30 минут бездействия, не чаще раза за 24 часа. "
              "Платёжные и реферальные уведомления приходят отдельно." if settings.circles_conversion_enabled else
              f"<b>Уведомления</b>\n\nНапоминание через {IDLE_NOTICE_MINUTES} минуты бездействия. "
              f"Уведомления по расписанию — {hours} по Москве."),
             [[("Отключить", "notices:off")] if user.opted_in else [("Включить", "notices:on")]])
    elif action == "support":
        name = settings.payment_support_username.lstrip("@")
        contact = f"Поддержка покупок · @{escape(name)}" if name else "Контакт поддержки пока недоступен."
        rows = [[("Поддержка покупок", f"https://t.me/{name}", "support", "primary")]] if name else []
        send(session, keyring, user.telegram_id, f"{contact}\n\n{legal_document_links()}", rows)
    elif direct and action in {"offer", "pay"} and len(args) >= 2 and args[0] in {"clip", "author"} and number(args[1]):
        target_id = number(args[1])
        if target_id > 2**31 - 1:
            return
        if action == "offer":
            page = min(number(args[2]), 999) if len(args) == 3 else 0
            await show_offer(session, keyring, user, args[0], target_id, page=page, stars=stars)
        elif len(args) == 3:
            await buy_direct(session, settings, keyring, user, args[0], target_id, args[2], request_key=version or None)
    elif direct and action == "bought" and args and args[0].startswith("g") and len(args[0]) == 37:
        from .circles_promotion_bot import show_gift
        await show_gift(session, settings, keyring, user, args[0][1:], min(number(args[1]),999) if len(args)>1 else 0)
    elif direct and action == "bought" and args:
        order = await session.get(Order, args[0])
        if order and order.customer_id == user.id and order.status == "paid" and order.purchase:
            if order.kind == "clip":
                await view(session, keyring, user, order.target_id, direct=True, stars=stars)
            else:
                await list_bundle(session, keyring, user, order, min(number(args[1]), 999) if len(args) > 1 else 0)
    elif direct and action == "profiletext" and value:
        author = await session.get(Author, value)
        if author and await session.get(AuthorAccess, (user.id, value)):
            send(session, keyring, user.telegram_id, f"<b>{render_text(author, 'name', transform=public_copy)}</b>\n{render_text(author, 'profile')}", protect=True)
    elif action == "next" or action in {"clip", "more", "skip"} and value:
        await view(session, keyring, user, value if action == "clip" else None,
                   author_id=value if action == "more" else None, direct=direct, stars=stars, after_id=value if action == "skip" else None)
    elif action in {"author", "reveal"} and value:
        await author_screen(session, keyring, user, value, reveal=action == "reveal", direct=direct, stars=stars)
    elif action == "trialviews" and value:
        from .circles_analytics import stage
        stage(session, user, "trial_views_cta", author_id=value)
        await shop(session, keyring, user, "views", direct=direct)
    elif action == "trialbuy" and value:
        from .circles_analytics import stage
        stage(session, user, "trial_cta", author_id=value)
        await show_offer(session, keyring, user, "author", value)
    elif action in {"like", "dislike"} and value:
        access = await session.get(ClipAccess, (user.id, value))
        clip = await session.scalar(select(Clip).join(Author).where(Clip.id == value, *visible()))
        if access and clip:
            from .circles_analytics import stage
            stage(session, user, "active")
            stage(session, user, action, clip_id=clip.id, author_id=clip.author_id)
            if access.access_kind == "trial" and access.trial_delivered_at:
                stage(session, user, "trial_" + action, clip_id=clip.id, author_id=clip.author_id)
            access.reaction = 1 if action == "like" else -1
            await session.flush()
            if callback_message_id:
                buttons = await clip_markup(session, user, clip, access.reaction, direct=direct)
                if saved := user.screen.get("trial_offer_markup"):
                    saved = loads(dumps(saved))
                    saved["inline_keyboard"][-2] = buttons["inline_keyboard"][0]
                    for row in saved["inline_keyboard"]:
                        for button in row:
                            if "callback_data" in button:
                                button["callback_data"] = button["callback_data"].partition("~")[0]
                    buttons = saved
                if version:
                    version_markup(buttons, version)
                if user.screen.get("trial_offer_markup"):
                    user.screen = {**user.screen, "trial_offer_markup": buttons}
                enqueue(session, keyring, None, user.telegram_id, "editMessageReplyMarkup", {
                    "chat_id": user.telegram_id, "message_id": callback_message_id, "reply_markup": buttons,
                })
    elif action in {"feed", "filter", "alt_feed"}:
        from .circles_models import Category
        categories = await session.scalars(select(Category).order_by(Category.sort_order, Category.id).limit(50))
        labels = {"all": "Любые", **{row.id: row.name for row in categories}}
        chosen = "alt" if action == "alt_feed" else args[0] if args else None
        if chosen in labels:
            user.gender = chosen
        if user.gender not in labels:
            user.gender = "all"
        active = labels[user.gender]
        filters = [(("• " if category == user.gender else "") + label, f"filter:{category}")
                   for category, label in labels.items()]
        send(session, keyring, user.telegram_id,
             f"{emoji('feed')} <b>Настройка ленты</b>\n\nКатегория: <b>{escape(active)}</b>",
             [filters[index:index + 2] for index in range(0, len(filters), 2)])
    elif action == "reminder":
        send(session, keyring, user.telegram_id, "Продолжим просмотр?",
             [[("Смотреть кружки", "next", "watch", "success")]])
    elif action == "promotion":
        from .circles_promotion_bot import show
        await show(session, settings, keyring, user, value)
    elif action == "gift" and args:
        from .circles_promotion_bot import show_gift
        await show_gift(session, settings, keyring, user, args[0], min(number(args[1]),999) if len(args)>1 else 0)
    elif action == "gifts":
        from .circles_promotion_bot import gifts
        await gifts(session, keyring, user, value)
    elif action == "authors":
        await browse_authors(session, keyring, user, value if direct else min(value, 9_999), direct=direct, stars=stars)
    elif direct and settings.circles_tasks_enabled and action in {"tasks", "claim", "task"}:
        from .circles_tasks import queue_check, show_task, show_tasks
        if action == "tasks":
            await show_tasks(session, settings, keyring, user, value)
        elif action == "task":
            await show_task(session, settings, keyring, user, value)
        else:
            await queue_check(session, settings, keyring, user, value)
    elif direct and action in {"tasks", "claim", "task"}:
        send(session, keyring, user.telegram_id, "В «Кружочках» теперь отдельные покупки.",
             [[("Смотреть анкеты", "authors:0")]])
    elif action == "shop" and (direct or (args and args[0] in KINDS)):
        kind = "views" if direct else args[0]
        await shop(session, keyring, user, kind, min(number(args[1]), 999) if len(args) > 1 else 0, direct=direct, stars=stars)
    elif action == "buy" and value and len(args) == 2:
        await buy(session, settings, keyring, user, value, args[1])
    elif action in {"reveals", "history", "purchases", "tasks"}:
        await list_screen(session, keyring, user, action, min(value, 999))
    elif action == "claim" and value:
        await claim_task(session, keyring, user, value)
    elif action == "task" and value:
        task = await session.get(Task, value)
        if task and task.published:
            done = await session.get(TaskClaim, (user.id, task.id))
            progress = min(task.target, await task_progress(session, user, task))
            send(session, keyring, user.telegram_id,
                 f"{emoji('tasks')} <b>{render_text(task, 'title')}</b>\n\nПрогресс: <b>{progress}/{task.target}</b>\n"
                 f"Награда: {task.reward} {KINDS[task.reward_kind]}" + (" · получена" if done else ""),
                 [[("Задания", "tasks:0")]])
    elif direct and action == "profile":
        remaining = f"Пробных кружков осталось: {user.trial_remaining}" if user.trial_remaining else "Пробный доступ использован. История и покупки"
        remaining += f"\nМои просмотры: <b>{user.views}</b>"
        if user.reveals:
            remaining += f"\nРанее выдано раскрытий: {user.reveals}."
        send(session, keyring, user.telegram_id, f"<b>Профиль</b>\n\n{remaining}",
             [[("Купить просмотры", "shop:views:0")],
              [("Мои кружки", "history:0"), ("Мои покупки", "purchases:0")],
              ([("Открытые анкеты", "reveals:0")] if settings.circles_campaigns_enabled else
               [("Открытые анкеты", "reveals:0"), ("Уведомления", "notices")]),
              [("Правила", "rules"), ("Поддержка", "support")]])
    elif action == "profile":
        invited = await session.scalar(select(func.count()).select_from(Customer).where(
            Customer.inviter_id == user.id, Customer.qualified_at.is_not(None)))
        send(session, keyring, user.telegram_id,
             f"{emoji('profile')} <b>Профиль</b>\n\n<b>Баланс</b>\n"
             f"{emoji('authors')} Раскрытий авторов: <b>{user.reveals}</b>\n"
             f"{emoji('balance')} Просмотров кружков: <b>{user.views}</b>\n"
             f"{emoji('invite')} Приглашено друзей: <b>{invited}</b>",
             [[(f"Просмотры: {user.views}", "shop:views:0", "shop", "success")],
              [("Мои кружки", "history:0"), ("Лента", "feed")],
              [("Пригласить друга", "invite"), ("Мои покупки", "purchases:0")],
              [("FAQ", "faq"), ("Правила", "rules")],
              ([("Открытые анкеты", "reveals:0")] if settings.circles_campaigns_enabled else
               [("Открытые анкеты", "reveals:0"), ("Уведомления", "notices")]),
              [("Купить просмотры", "shop:views:0", "shop", "success")],
              [("Поддержка", "support")]])
    elif action == "invite":
        username = settings.interface_bot_username.lstrip("@")
        link = f"https://t.me/{escape(username)}?start=ref_{user.id}" if username else ""
        send(session, keyring, user.telegram_id,
             f"{emoji('invite')} <b>Пригласить друга</b>\n\n{link}" if link else "Ссылка пока недоступна.")
    elif action in {"faq", "rules"}:
        details = ("Просмотр нового кружка стоит один просмотр. Полная анкета стоит одно раскрытие. "
                   "Повторный доступ бесплатный. Просмотры и раскрытия можно получить в магазине или за задания.")
        if direct:
            details = ("Для знакомства доступен пробный кружок. Остаток указан в профиле. "
                       "Новый пробный доступ не сохраняется в «Мои кружки»; видео удаляется через минуту или при уходе с экрана. "
                       "Новые кружки открываются за просмотры из магазина. "
                       "Анкеты и повторные просмотры бесплатны. Контакт и комплект кружков можно купить отдельно.")
        if action == "rules":
            details += f"\n\n{legal_document_links()}"
        send(session, keyring, user.telegram_id,
             f"{emoji('info')} <b>{'FAQ' if action == 'faq' else 'Правила'}</b>\n\n{details}")
    elif not callback and command == "/help":
        send(session, keyring, user.telegram_id, f"<b>Документы</b>\n\n{legal_document_links()}")
    elif not callback and command in LEGAL_DOCUMENTS:
        send(session, keyring, user.telegram_id, legal_document_links(command))
    else:
        name = escape(str(actor.get("first_name") or "")[:128])
        footer = ""
        if command == "/start" and not callback:
            if user.opted_in and not settings.circles_campaigns_enabled:
                footer += "\n\nНапоминания включены. Настроить их можно в разделе «Профиль → Уведомления»."
            footer += f"\n\n{legal_document_links()}"
        viewing = "Первый просмотр списывает один просмотр, повторный бесплатный"
        if direct:
            viewing = f"Пробных кружков осталось: {user.trial_remaining}. Пробное видео доступно минуту и не сохраняется в историю."
        greeting = f'Привет, <a href="tg://user?id={user.telegram_id}">{name}</a>!' if name else "Привет!"
        send(session, keyring, user.telegram_id,
             f"{emoji('welcome')} <b>{greeting} Я — бот «Кружочки»</b>\n\n"
             f"{emoji('video')} <i>Смотри кружки и открывай анкеты авторов</i>\n"
             f"{emoji('see')} <i>{viewing}</i>\n"
             f"{emoji('react')} <i>Ставь реакции и находи интересных авторов</i>\n\n"
             f"Нажми «Смотреть кружки», чтобы начать {emoji('down')}{footer}", welcome=True, direct=direct, random_enabled=direct and settings.circles_random_enabled)



async def list_bundle(session, keyring, user, order, page):
    if str(order.id).startswith("g"):
        from .circles_promotion_bot import show_gift
        return await show_gift(session, session.info.get("transport_settings"), keyring, user, order.order_id, page)
    clips = order.purchase["clips"]
    rows = [[(f"Открыть кружок {page * PAGE + index + 1}", f"clip:{item['id']}")]
            for index, item in enumerate(clips[page * PAGE:(page + 1) * PAGE])]
    rows.extend(pager(f"bought:{order.id}", page, max(0, len(clips) - page * PAGE)))
    rows.append([("Анкета и контакт", f"author:{order.target_id}")])
    send(session, keyring, user.telegram_id, f"<b>{formatted_title(order.purchase)}</b>\nВыберите кружок",
         rows)


async def delivery_media(session, settings, chat_id, payload, *, outbox_id=None):
    from .models import Media

    return await session.scalar(select(Media).join(Clip, Clip.media_id == Media.id).join(Author)
        .join(ClipAccess, ClipAccess.clip_id == Clip.id).join(Customer, Customer.id == ClipAccess.customer_id)
        .where(Clip.id == payload.get("circles_clip_id"), Customer.id == payload.get("customer_id"),
            Customer.telegram_id == chat_id, Customer.is_test == (settings.payment_environment == "test"),
            or_(ClipAccess.access_kind == "permanent", and_(ClipAccess.access_kind == "trial",
                ClipAccess.trial_outbox_id == outbox_id if outbox_id is not None else False,
                ClipAccess.trial_delivered_at.is_(None), ClipAccess.trial_restored.is_(False)))))
