"""A gift is a durable entitlement, never another monetary sale."""
import asyncio
import secrets
from collections import Counter
from datetime import timedelta
from html import escape
from zoneinfo import ZoneInfo

from sqlalchemy import delete, or_, select, text
from sqlalchemy.dialects.postgresql import insert

from .circles_models import Author, AuthorAccess, Clip, ClipAccess, Customer, Order
from .circles_promotion_models import Promotion, PromotionChange, PromotionGift
from .models import utcnow

TITLE = "Новогодняя акция · анкета + подарок"
MESSAGE = ("Пупсик, у нас подарки 🎁\nКупи комплект любимого автора — второй случайный комплект получишь бесплатно.\n"
           "Подарок выбирается из всего каталога после оплаты; категория может отличаться.")
TEMPLATES = (
    "Пупсик, у нас подарки 🎁 Купи комплект автора — второй случайный комплект получи бесплатно.",
    "Двойное знакомство 👀 Выбирай анкету: к каждой покупке комплекта дарим ещё один случайный комплект.",
    "Любимый автор и приятный сюрприз ✨ Купи комплект — ещё одна случайная анкета в подарок.",
    "Хочется продолжения? 🎁 Открой комплект автора, а второй случайный комплект мы подарим.",
)
DISCLOSURE = ("🎁 <b>Случайная анкета в подарок</b>\nДругой комплект из всего каталога; категория может отличаться. "
              "В комплект входят кружки на момент покупки, закрытая анкета и доступный контакт.")


def template_defaults():
    from .circles_ui import EMOJI
    ident, fallback = EMOJI["see"]
    return [{"message": fallback + " " + message, "rich_text": {"message": [
        {"type": "custom_emoji", "offset": 0, "length": len(fallback.encode('utf-16-le')) // 2,
         "custom_emoji_id": ident}]}} for message in TEMPLATES]


def enabled(settings):
    return bool(settings and settings.circles_enabled and settings.circles_promotions_enabled)


async def active(session, settings=None):
    settings = settings or session.info.get("transport_settings")
    if not enabled(settings):
        return None
    key = (settings.interface_bot_id, settings.payment_environment == "test")
    cache = session.info.setdefault("circles_promotion", {})
    if key not in cache:
        cache[key] = await session.scalar(select(Promotion).where(Promotion.interface_bot_id == key[0],
            Promotion.is_test == key[1], Promotion.enabled))
    return cache[key]


def candidates(user, exclude=None):
    unseen = select(Clip.id).where(Clip.author_id == Author.id, Clip.published_at.is_not(None),
        Clip.archived_at.is_(None), ~select(ClipAccess.clip_id).where(ClipAccess.customer_id == user.id,
            ClipAccess.clip_id == Clip.id, ClipAccess.access_kind == "permanent").correlate_except(ClipAccess).exists()).exists()
    return select(Author.id).where(Author.published, Author.resale_allowed,
        Author.telegram_username.is_not(None), Author.telegram_username != "",
        or_(Author.rub_price_cents > 0, Author.price_cents > 0), unseen,
        Author.id != exclude if exclude is not None else True,
        ~select(Order.id).where(Order.customer_id == user.id, Order.kind == "author",
            Order.target_id == Author.id, Order.status == "paid").correlate_except(Order).exists(),
        ~select(PromotionGift.order_id).where(PromotionGift.customer_id == user.id,
            PromotionGift.author_id == Author.id, PromotionGift.purchase.is_not(None)).correlate_except(PromotionGift).exists())


async def attach(session, user, kind, offer):
    if kind != "author" or offer is None:
        return offer
    promotion = await active(session)
    if not promotion or promotion.is_test != user.is_test:
        return offer
    price, purchase = offer
    if await session.scalar(candidates(user, purchase["author_id"]).limit(1)) is None:
        return offer
    return price, {**purchase, "promotion": {"id": promotion.id, "version": promotion.version,
        "interface_bot_id": promotion.interface_bot_id, "is_test": promotion.is_test,
        "title": promotion.title, "rule": "author-random-gift-v1"}}


def note(purchase):
    return "\n\n" + DISCLOSURE if purchase and purchase.get("promotion") else ""


async def record(session, promotion_id, key, data, *, at=None):
    await session.execute(insert(PromotionChange).values(promotion_id=promotion_id, key=key,
        at=at or utcnow(), data=data).on_conflict_do_nothing(index_elements=[PromotionChange.key]))


async def created(session, order):
    promotion = (order.purchase or {}).get("promotion")
    if promotion:
        await record(session, promotion["id"], "created:" + order.id, {"created": 1}, at=order.created_at)


async def behavior(session, rows):
    entries = [{"promotion_id": row.data["promotion_id"], "key": "event:" + row.id, "at": row.at,
                "data": {row.kind: 1}} for row in rows if row.kind in {"promotion_open", "promotion_offer", "promotion_method"}
               and type(row.data.get("promotion_id")) is int]
    if entries:
        await session.execute(insert(PromotionChange).values(entries).on_conflict_do_nothing(index_elements=[PromotionChange.key]))


async def promised(session, user, order, settings, *, paid_at=None):
    offer = (order.purchase or {}).get("promotion")
    if (not offer or order.customer_id != user.id or order.is_test != user.is_test
            or order.kind != "author" or offer.get("rule") != "author-random-gift-v1"
            or offer.get("interface_bot_id") != order.interface_bot_id or offer.get("is_test") != order.is_test):
        return False
    # Honor the saved contract even after the feature or promotion is disabled.
    promotion = await session.get(Promotion, offer["id"])
    if not promotion or promotion.interface_bot_id != order.interface_bot_id or promotion.is_test != order.is_test:
        return False
    created = await session.scalar(insert(PromotionGift).values(order_id=order.id,
        promotion_id=promotion.id, customer_id=user.id, interface_bot_id=order.interface_bot_id,
        is_test=user.is_test, version=offer["version"], status="pending", due_at=utcnow(), created_at=utcnow())
        .on_conflict_do_nothing().returning(PromotionGift.order_id))
    if created:
        currency = "XTR" if order.provider == "telegram_stars" else order.gateway_currency if order.provider == "hosted" else "USD"
        amount = order.stars_amount if currency == "XTR" else order.gateway_amount if order.provider == "hosted" else order.price_cents
        facts = {"paid": 1, "promised": 1, currency: amount, "paid_" + currency: 1}
        if order.provider == "hosted":
            from .gateway_models import GatewayCheckout
            gateway = await session.scalar(select(GatewayCheckout).where(GatewayCheckout.target_kind == "circles",
                GatewayCheckout.target_id == order.id).limit(1))
            if gateway and gateway.charged_amount is not None:
                facts["buyer_fee_" + currency] = gateway.charged_amount - amount
                facts["buyer_fee_known"] = 1
            if gateway and gateway.merchant_amount is not None and gateway.merchant_currency == currency:
                facts["merchant_" + currency] = gateway.merchant_amount
                facts["merchant_known"] = 1
        await record(session, promotion.id, "paid:" + order.id, facts, at=paid_at)
    return True


async def refund(session, order_id):
    gift = await session.get(PromotionGift, order_id, with_for_update=True)
    if gift:
        gift.status = "review"
        await record(session, gift.promotion_id, "refund:" + order_id, {"refunds": 1})


async def tick(sessions, settings, keyring):
    # Started obligations continue independently of enabling new offers.
    if not settings.circles_enabled:
        return False
    async with asyncio.timeout(2), sessions() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout='500ms'"))
        await session.execute(text("SET LOCAL lock_timeout='50ms'"))
        ident = await session.scalar(select(PromotionGift.order_id).where(
            PromotionGift.interface_bot_id == settings.interface_bot_id,
            PromotionGift.is_test == (settings.payment_environment == "test"),
            PromotionGift.status.in_(("pending", "waiting")), PromotionGift.due_at <= utcnow())
            .order_by(PromotionGift.due_at, PromotionGift.order_id).limit(1))
        if ident is None:
            return False
        # Match checkout lock ordering: customer before its mutable entitlements.
        customer_id = await session.scalar(select(PromotionGift.customer_id).where(PromotionGift.order_id == ident))
        user = await session.scalar(select(Customer).where(Customer.id == customer_id).with_for_update(skip_locked=True))
        if user is None:
            return False
        gift = await session.scalar(select(PromotionGift).where(PromotionGift.order_id == ident,
            PromotionGift.status.in_(("pending", "waiting"))).with_for_update(skip_locked=True))
        if gift is None:
            return False
        order = await session.get(Order, ident)
        if order.status != "paid":
            gift.status = "review"
            return True
        from .circles_bot import sale_offer
        ids = list(await session.scalars(candidates(user, order.target_id).order_by(Author.id).limit(1001)))
        quote = None
        # Never silently sample a prefix of a larger catalogue.
        attempts = 0
        while ids and len(ids) <= 1000 and attempts < 3:
            attempts += 1
            author_id = secrets.choice(ids)
            quote = await sale_offer(session, "author", author_id, rubles=True)
            if quote is None:
                quote = await sale_offer(session, "author", author_id)
            if quote:
                break
            ids.remove(author_id)
        if not quote:
            first = gift.status != "waiting"
            gift.status, gift.due_at = "waiting", utcnow() + timedelta(minutes=15)
            if first:
                from .payments import enqueue
                enqueue(session, keyring, None, user.telegram_id, "sendMessage", {
                    "chat_id": user.telegram_id, "text": "🎁 Подарок сохранён за вами. Подходящий комплект пока недоступен; сообщим, когда он появится."},
                    interface_bot_id=gift.interface_bot_id)
            return True
        _, purchase = quote
        gift.author_id, gift.purchase = purchase["author_id"], purchase
        await session.execute(insert(ClipAccess).values([{"customer_id": user.id, "clip_id": c["id"],
            "access_kind": "permanent"} for c in purchase["clips"]]).on_conflict_do_update(
                index_elements=[ClipAccess.customer_id, ClipAccess.clip_id], set_={"access_kind": "permanent"}))
        await session.execute(insert(AuthorAccess).values(customer_id=user.id, author_id=gift.author_id).on_conflict_do_nothing())
        gift.status, gift.issued_at = "issued", utcnow()
        from .circles_ui import markup, payment_message
        from .payments import enqueue
        enqueue(session, keyring, None, user.telegram_id, "sendMessage", {"chat_id": user.telegram_id,
            **payment_message("Ваш подарок готов", f"<b>{escape(purchase['title'])}</b> — комплект по акции.\n"
                "Покупка и подарок доступны для повторного просмотра в «Моих покупках».", icon="purchases"),
            "protect_content": True, "reply_markup": markup([
                [("Открыть покупку", f"bought:{order.id}", "purchases", "success")],
                [("Открыть подарок", f"gift:{order.id}", "purchases", "primary")]])}, interface_bot_id=gift.interface_bot_id)
        await record(session, gift.promotion_id, "issued:" + gift.order_id, {"issued": 1})
        return True


async def collect(session, now):
    from .circles_analytics_collect import save
    from .maintenance import ReportSnapshot
    expired = select(PromotionChange.id).where(PromotionChange.key.like('event:%'),
        PromotionChange.processed_at < now-timedelta(days=30)).order_by(PromotionChange.processed_at,PromotionChange.id).limit(500)
    await session.execute(delete(PromotionChange).where(PromotionChange.id.in_(expired)))
    rows = list(await session.scalars(select(PromotionChange).where(PromotionChange.processed_at.is_(None))
        .order_by(PromotionChange.id).limit(500)))
    grouped = {ident: [] for ident in await session.scalars(select(Promotion.id).order_by(Promotion.id).limit(100))}
    for row in rows:
        grouped.setdefault(row.promotion_id, []).append(row)
    for ident, changes in grouped.items():
        key = f"circles:promotion:{ident}"
        old = await session.get(ReportSnapshot, key)
        daily = dict((old.payload if old else {}).get("daily", {}))
        for row in changes:
            day = row.at.astimezone(ZoneInfo('Europe/Moscow')).date().isoformat()
            totals = Counter(daily.get(day, {}))
            totals.update(row.data)
            daily[day] = dict(totals)
            row.processed_at = now
        cutoff=(now.astimezone(ZoneInfo('Europe/Moscow')).date()-timedelta(days=179)).isoformat()
        daily={day: values for day,values in daily.items() if day >= cutoff}
        await session.flush()
        pending=await session.scalar(select(PromotionChange.id).where(PromotionChange.promotion_id == ident,
            PromotionChange.processed_at.is_(None)).limit(1))
        await save(session, key, {"daily": daily, "source_at": now.isoformat(), "complete": pending is None}, now)
    return len(rows)
