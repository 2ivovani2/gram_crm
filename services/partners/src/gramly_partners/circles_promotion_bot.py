"""Promotion screens share the existing screen owner and access checks."""
from html import escape

from sqlalchemy import select

from .circles_models import Author
from .circles_promotion_models import PromotionGift
from .circles_promotions import DISCLOSURE, active, candidates
from .circles_ui import emoji


async def show(session, settings, keyring, user, page=0):
    from .circles_analytics import stage
    from .circles_bot import PAGE, pager, send, usd
    from .circles_text import render_text
    promotion = await active(session, settings)
    if not promotion:
        send(session, keyring, user.telegram_id, "Акция сейчас недоступна.", [[("Анкеты", "authors:0")]])
        return
    ids = list(await session.scalars(candidates(user).order_by(Author.id).limit(1001)))
    if not 2 <= len(ids) <= 1000:
        send(session, keyring, user.telegram_id, "Для вас пока нет пары доступных комплектов по акции.",
             [[("Мои покупки", "purchases:0"), ("Анкеты", "authors:0")]])
        return
    authors = list(await session.scalars(select(Author).where(Author.id.in_(ids))
        .order_by(Author.id.desc()).offset(page * PAGE).limit(PAGE+1)))
    rows = [[(f"{a.name[:40]} · {usd(a.rub_price_cents)} ₽" if a.rub_price_cents else
              f"{a.name[:40]} · {usd(a.price_cents)} USD", f"offer:author:{a.id}", "purchases", "success")] for a in authors[:PAGE]]
    rows.extend(pager("promotion", page, max(0,len(ids)-page*PAGE)))
    stage(session, user, "promotion_open", promotion_id=promotion.id)
    send(session, keyring, user.telegram_id, f"{emoji('purchases')} <b>{escape(promotion.title)}</b>\n\n"
         f"{render_text(promotion, 'message')}\n\n{DISCLOSURE}\n\n"
         "Выберите автора. Цена основного комплекта сохраняется; комиссия платёжного сервиса — отдельно.", rows)


async def gifts(session, keyring, user, page=0):
    from .circles_bot import PAGE, pager, send
    entries = list(await session.scalars(select(PromotionGift).where(PromotionGift.customer_id == user.id)
        .order_by(PromotionGift.created_at.desc(),PromotionGift.order_id).offset(page*PAGE).limit(PAGE+1)))
    rows=[]
    for gift in entries[:PAGE]:
        if gift.purchase:
            rows.append([("🎁 " + gift.purchase['title'][:45], f"gift:{gift.order_id}", "purchases", None)])
    rows.extend(pager("gifts", page, len(entries)))
    statuses={"pending":"Подбираем подарок", "waiting":"Ожидает подходящего комплекта", "review":"На проверке", "issued":"Подарок выдан"}
    body="\n".join(statuses[g.status] for g in entries[:PAGE] if not g.purchase)
    send(session,keyring,user.telegram_id,f"{emoji('purchases')} <b>Подарки по акции</b>\n\n" +
         (body or "Выберите подаренный комплект." if entries else "Подарки появятся после подходящей покупки по акции."),rows)


async def show_gift(session, settings, keyring, user, ident, page=0):
    from .circles_bot import PAGE, pager, send
    gift = await session.get(PromotionGift, ident)
    if not gift or gift.customer_id != user.id or gift.is_test != user.is_test or not gift.purchase:
        send(session,keyring,user.telegram_id,"Подарок пока недоступен.", [[("Мои подарки", "gifts:0")]])
        return
    clips=gift.purchase['clips']
    rows=[[(f"Открыть кружок {page*PAGE+i+1}",f"clip:{item['id']}")] for i,item in enumerate(clips[page*PAGE:(page+1)*PAGE])]
    rows.extend(pager(f"gift:{ident}",page,max(0,len(clips)-page*PAGE)))
    rows.append([("Анкета и контакт", f"author:{gift.author_id}")])
    send(session,keyring,user.telegram_id,f"{emoji('purchases')} <b>{escape(gift.purchase['title'])}</b>\nПодарок по акции · повторный просмотр бесплатный.",rows)
