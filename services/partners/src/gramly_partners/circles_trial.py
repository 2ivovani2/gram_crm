"""Single-delivery trial grants; all continuations use the durable outbox."""
import asyncio
from datetime import timedelta
from decimal import Decimal
from json import dumps, loads

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from .circles_models import Author, Clip, ClipAccess, Customer, TrialRank
from .maintenance import ReportSnapshot
from .models import Outbox, utcnow


def rank_key(is_test):
    return f"circles:trial-ranking:{int(is_test)}"


async def publish_rank(session, is_test, counts):
    # The caller owns one bounded transaction: a timeout rolls back the entire new ranking.
    async with asyncio.timeout(3):
        catalog = (await session.execute(select(Clip.id, Clip.author_id, Author.gender, Clip.sort_order)
            .join(Author).where(Clip.published_at.is_not(None), Clip.archived_at.is_(None), Author.published)
            .limit(50_001))).all()
        previous = list(await session.scalars(select(TrialRank).where(TrialRank.is_test == is_test).limit(50_001)))
        if max(len(catalog), len(previous)) > 50_000:
            raise ValueError("trial_rank_working_set_limit")
        old = {r.clip_id: (r.author_id, r.category, r.sort_order, r.likes, r.quality, r.reactions) for r in previous}
        current = {c.id: (c.author_id, c.gender, c.sort_order, counts[c.id]["likes"],
                         (Decimal(counts[c.id]["likes"] + 2) / Decimal(sum(counts[c.id].values()) + 4)).quantize(Decimal("1e-18")),
                         sum(counts[c.id].values())) for c in catalog}
        changed = [{"is_test": is_test, "clip_id": ident, "author_id": row[0], "category": row[1],
                    "sort_order": row[2], "likes": row[3], "quality": row[4], "reactions": row[5]} for ident, row in current.items() if old.get(ident) != row]
        for offset in range(0, len(changed), 500):
            statement = insert(TrialRank).values(changed[offset:offset + 500])
            await session.execute(statement.on_conflict_do_update(index_elements=[TrialRank.is_test, TrialRank.clip_id],
                set_={k: getattr(statement.excluded, k) for k in ("author_id", "category", "sort_order", "likes", "quality", "reactions")}))
        removed = list(old.keys() - current.keys())
        for offset in range(0, len(removed), 500):
            await session.execute(delete(TrialRank).where(TrialRank.is_test == is_test, TrialRank.clip_id.in_(removed[offset:offset + 500])))
        await session.execute(insert(ReportSnapshot).values(key=rank_key(is_test), parameters={}, payload={"clips": len(current), "quality_version": 2},
            collected_at=utcnow()).on_conflict_do_update(index_elements=[ReportSnapshot.key],
                set_={"payload": {"clips": len(current), "quality_version": 2}, "collected_at": utcnow()}))


async def best_clip(session, user, author_id=None):
    from .circles_bot import visible
    snapshot = await session.get(ReportSnapshot, rank_key(user.is_test))
    if snapshot is None:
        return None
    query = select(Clip).join(Author).join(TrialRank, TrialRank.clip_id == Clip.id).where(
        TrialRank.is_test == user.is_test, *visible(), ~select(ClipAccess.clip_id).where(
            ClipAccess.customer_id == user.id, ClipAccess.clip_id == Clip.id,
            (ClipAccess.access_kind == "permanent") | ClipAccess.trial_delivered_at.is_not(None)
            | ClipAccess.trial_restored.is_(False)).exists())
    if author_id is not None:
        query = query.where(TrialRank.author_id == author_id, Clip.author_id == author_id)
    elif user.gender != "all":
        query = query.where(TrialRank.category == user.gender, Author.gender == user.gender)
    settings = session.info.get("transport_settings")
    if settings and settings.circles_conversion_enabled and snapshot.payload.get("quality_version") == 2:
        query = query.order_by(TrialRank.quality.desc().nulls_last(), TrialRank.reactions.desc(), TrialRank.clip_id)
    else:
        query = query.order_by(TrialRank.likes.desc(), TrialRank.sort_order, TrialRank.clip_id)
    return await session.scalar(query.limit(1))


async def delivered(session, settings, keyring, user, clip_id, outbox_id, message_id, metadata):
    from .circles_analytics import stage
    from .circles_bot import paid_target, public_copy, sale_offer
    from .circles_screen import enqueue_screen, finish_screen
    from .circles_text import render_text
    from .circles_ui import emoji, markup
    access = await session.get(ClipAccess, (user.id, clip_id))
    if not access or access.trial_outbox_id != outbox_id or access.trial_delivered_at is not None:
        return False
    now = utcnow()
    access.trial_message_id, access.trial_delivered_at, access.trial_expires_at = message_id, now, now + timedelta(seconds=60)
    cleanup = Outbox(chat_id=user.telegram_id, method="deleteMessage", due_at=access.trial_expires_at,
                    payload_ciphertext=keyring.encrypt(dumps({"chat_id": user.telegram_id, "message_id": message_id,
                                                             "_circles_cleanup": True})))
    session.add(cleanup)
    stage(session, user, "trial_delivery", key=f"trial:{outbox_id}", clip_id=clip_id)
    if user.screen.get("pending", {}).get("id") != outbox_id:
        cleanup.due_at = now
        return True
    await finish_screen(session, keyring, user, outbox_id, metadata, message_id, "video", True)
    clip = await session.get(Clip, clip_id)
    author = await session.get(Author, clip.author_id)
    product = await sale_offer(session, "author", author.id, stars=bool(author.stars_price),
                               rubles=not author.stars_price and not author.price_cents, user=user)
    purchased = await paid_target(session, user, "author", author.id)
    text = (f"{emoji('see')} <b>Понравилось, пупсик?</b>\nЭто был пробный кружок. "
            f"Хочешь продолжение с <b>{render_text(author, 'name', transform=public_copy)}</b>?\n\n")
    conversion = settings.circles_conversion_enabled
    if conversion:
        text = (f"{emoji('see')} <b>Понравилось, пупсик?</b>\n"
                "Продолжим? Выбери пакет просмотров и открывай кружки, которые тебе нравятся.\n\n")
    rows = [[("Хочу ещё · выбрать просмотры", f"trialviews:{author.id}", "shop", "success")]] if conversion else []
    if purchased:
        rows.append([("Открыть покупку", f"bought:{purchased.id}", "purchases", "success")])
        if not conversion:
            text += "Комплект уже куплен и доступен в разделе «Мои покупки»."
    elif product:
        rows.append([("Анкета + подарок" if product[1].get("promotion") else "Все кружки автора", f"trialbuy:{author.id}", "purchases", "success")])
        from .circles_promotions import note as promotion_note
        text += promotion_note(product[1])
        if not conversion:
            text += "Открой комплект — купленные кружки останутся доступны для повторного просмотра."
    elif not conversion:
        text += "Продолжим знакомство? Купи просмотры и выбирай интересных авторов."
    if not conversion:
        rows.append([("Купить просмотры", "shop:views:0", "shop", "primary")])
    rows.extend([[("Другие анкеты", "authors:0", "authors", None)],
                 [("Нравится", f"like:{clip_id}", "like", None), ("Не нравится", f"dislike:{clip_id}", "dislike", None)]])
    text += "\n\n<i>Пробное видео доступно одну минуту после отправки и не сохраняется в «Мои кружки».</i>"
    request = {"customer": user, "settings": settings, "force_send": True, "trial_offer": clip_id,
               "trial_video_message_id": message_id}
    session.info["circles_screen"] = request
    try:
        enqueue_screen(session, keyring, user.telegram_id, "sendMessage", {
            "chat_id": user.telegram_id, "text": text, "parse_mode": "HTML", "reply_markup": markup(rows, navigation=True)})
        await session.flush()
        access.trial_offer_outbox_id = request["row"].id
        user.screen = {**user.screen, "trial_video_message_id": message_id,
                       "pending": {"id": request["row"].id, "action": "trial_offer"}}
    finally:
        session.info.pop("circles_screen", None)
    return True


async def failed(session, row, keyring):
    """Restore only definitely undelivered attempts, never an ambiguous send."""
    if row.method != "sendVideoNote" or row.status not in {"dead", "cancelled"}:
        return
    payload = loads(keyring.decrypt(row.payload_ciphertext))
    ident = payload.get("customer_id")
    if not ident:
        return
    user = await session.get(Customer, ident, with_for_update=True)
    access = await session.get(ClipAccess, (ident, payload.get("circles_clip_id")))
    if (user and access and access.trial_outbox_id == row.id
            and not access.trial_delivered_at and not access.trial_restored):
        user.trial_remaining += 1
        access.trial_restored = True
