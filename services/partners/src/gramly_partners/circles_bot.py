"""Private storefront interactions, serialized on the customer's row."""
from datetime import UTC, datetime, timedelta
from html import escape
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy import update as sql_update
from sqlalchemy.dialects.postgresql import insert

from .bot import LEGAL_COMMANDS, LEGAL_DOCUMENTS, button, legal_document_links
from .circles_models import Author, AuthorAccess, Clip, ClipAccess, Customer, Order, Pack, Task, TaskClaim
from .config import DEFAULT_OWNER_ICONS
from .models import IdempotencyRecord, Outbox, utcnow
from .payments import _invoice_markup, enabled, enqueue, usd

MOSCOW = ZoneInfo("Europe/Moscow")
KINDS = {"views": "просмотров", "reveals": "раскрытий"}
MENU = [
    [("Смотреть кружки", "next"), ("Анкеты", "authors:0")],
    [("Лента", "feed"), ("Профиль", "profile")],
    [("Задания", "tasks:0"), ("Магазин", "shop:views:0")],
]
PAGE = 10


def number(value: str) -> int:
    return int(value) if value.isascii() and value.isdigit() and len(value) <= 18 else 0


def markup(rows):
    return {"inline_keyboard": [[{**button(label, "program", data=f"circles:{action}"),
                                  "icon_custom_emoji_id": DEFAULT_OWNER_ICONS["program"]}
                                 for label, action in row] for row in rows]}


def send(session, keyring, buyer, text, rows=()):
    enqueue(session, keyring, None, buyer, "sendMessage", {
        "chat_id": buyer, "text": text, "parse_mode": "HTML", "reply_markup": markup([*rows, *MENU]),
    })


def next_daily(at: datetime) -> datetime:
    local = at.astimezone(MOSCOW)
    due = local.replace(hour=18, minute=0, second=0, microsecond=0)
    return (due if due > local else due + timedelta(days=1)).astimezone(UTC)


def visible():
    return (Clip.published_at.is_not(None), Clip.archived_at.is_(None), Author.published.is_(True))


async def customer(session, actor, is_test, at, ref):
    ident = actor["id"]
    inviter = None
    if ref.startswith("ref_") and (inviter_id := number(ref[4:])):
        inviter = await session.scalar(select(Customer.id).where(Customer.id == inviter_id,
            Customer.is_test == is_test, Customer.telegram_id != ident))
    await session.execute(insert(Customer).values(telegram_id=ident, is_test=is_test,
        inviter_id=inviter, last_activity_at=at).on_conflict_do_nothing(
        index_elements=[Customer.telegram_id, Customer.is_test]))
    user = (await session.scalars(select(Customer).where(Customer.telegram_id == ident,
        Customer.is_test == is_test).with_for_update())).one()
    if at >= user.last_activity_at:
        user.last_activity_at = at
        user.notice_revision += 1
        if user.opted_in:
            user.idle_due = at + timedelta(minutes=3)
        user.username = str(actor.get("username") or "")[:64]
        user.name = " ".join(str(actor.get(key) or "") for key in ("first_name", "last_name")).strip()[:160]
        day = at.astimezone(MOSCOW).date()
        if user.visit_day is None or day > user.visit_day:
            user.streak = user.streak + 1 if user.visit_day == day - timedelta(days=1) else 1
            user.visit_day = day
    return user


async def shop(session, keyring, user, kind, page=0, note=""):
    packs = list(await session.scalars(select(Pack).where(Pack.published, Pack.kind == kind)
        .order_by(Pack.units).offset(page * PAGE).limit(PAGE + 1)))
    rows = [[(f"{p.units} {KINDS[kind]} · ${usd(p.price_cents)}", f"buy:{p.id}:{uuid4().hex}")] for p in packs[:PAGE]]
    rows.extend(pager(f"shop:{kind}", page, len(packs)))
    rows.append([("Раскрытия автора", "shop:reveals:0")] if kind == "views" else [("Просмотры", "shop:views:0")])
    send(session, keyring, user.telegram_id, f"<b>Магазин</b>\n{note}" +
         ("" if packs else "\nПакеты пока не опубликованы."), rows)


def pager(route, page, count):
    return ([[("Назад", f"{route}:{page - 1}")]] if page else []) + (
        [[("Далее", f"{route}:{page + 1}")]] if count > PAGE and page < 999 else [])


async def view(session, keyring, user, clip_id=None, *, author_id=None):
    access = await session.get(ClipAccess, (user.id, clip_id)) if clip_id else None
    query = select(Clip).join(Author)
    if access is None:
        query = query.where(*visible())
    if author_id is not None:
        query = query.where(Clip.author_id == author_id)
    if clip_id:
        query = query.where(Clip.id == clip_id)
    else:
        query = query.where(~select(ClipAccess.clip_id).where(
            ClipAccess.clip_id == Clip.id, ClipAccess.customer_id == user.id).exists())
        if author_id is None and user.gender != "all":
            query = query.where(Author.gender == user.gender)
        query = query.order_by(Clip.sort_order, Clip.id)
    clip = await session.scalar(query.limit(1))
    if not clip:
        send(session, keyring, user.telegram_id, "Новых кружков по этому фильтру пока нет.",
             [[("История просмотров", "history:0")]])
        return
    if not access:
        if not user.views:
            await shop(session, keyring, user, "views", note="Закончились просмотры. Выберите пакет.")
            return
        user.views -= 1
        user.qualified_at = user.qualified_at or utcnow()
        access = ClipAccess(customer_id=user.id, clip_id=clip.id)
        session.add(access)
        await session.flush()
    enqueue(session, keyring, None, user.telegram_id, "sendVideoNote", {
        "chat_id": user.telegram_id, "circles_clip_id": clip.id, "customer_id": user.id,
    })
    await clip_actions(session, keyring, user, clip)


async def clip_actions(session, keyring, user, clip):
    counts = dict((await session.execute(select(ClipAccess.reaction, func.count()).where(
        ClipAccess.clip_id == clip.id, ClipAccess.reaction != 0).group_by(ClipAccess.reaction))).all())
    send(session, keyring, user.telegram_id, escape(clip.title), [
        [(f"👍 {counts.get(1, 0)}", f"like:{clip.id}"), (f"👎 {counts.get(-1, 0)}", f"dislike:{clip.id}")],
        [("Анкета автора", f"author:{clip.author_id}"), ("Другие кружки автора", f"more:{clip.author_id}")],
        [("Следующий кружок", "next")],
    ])


async def author_screen(session, keyring, user, author_id, *, reveal=False):
    author = await session.get(Author, author_id)
    access = await session.get(AuthorAccess, (user.id, author_id))
    if not author or not (author.published or access):
        send(session, keyring, user.telegram_id, "Анкета недоступна.")
        return
    if reveal and not access:
        if not user.reveals:
            await shop(session, keyring, user, "reveals", note="Закончились раскрытия автора.")
            return
        user.reveals -= 1
        access = AuthorAccess(customer_id=user.id, author_id=author.id)
        session.add(access)
    text = f"<b>{escape(author.name)}</b>\n{escape(author.profile)}" if access else escape(author.teaser)
    rows = [] if access else [[("Раскрыть автора · 1 раскрытие", f"reveal:{author.id}")]]
    send(session, keyring, user.telegram_id, text, [*rows, [("Кружки автора", f"more:{author.id}")]])


async def task_progress(session, user, task):
    if task.kind == "streak":
        return user.streak
    if task.kind == "clips":
        return await session.scalar(select(func.count()).select_from(ClipAccess).where(ClipAccess.customer_id == user.id))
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


async def buy(session, settings, keyring, user, pack_id, attempt):
    if len(attempt) != 32 or any(char not in "0123456789abcdef" for char in attempt):
        return
    scope = f"circles:checkout:{user.id}"
    receipt = await session.get(IdempotencyRecord, (scope, attempt))
    original = await session.get(Order, receipt.response["order_id"]) if receipt else None
    if original and original.pack_id != pack_id:
        return
    if original and original.status in {"paid", "cancelled", "expired", "review"}:
        send(session, keyring, user.telegram_id, "Этот счёт уже обработан.", [[("Открыть магазин", "shop:views:0")]])
        return
    pack = await session.get(Pack, pack_id)
    if not settings.circles_checkout_enabled or not enabled(settings, "crypto_pay") or not pack or not pack.published:
        send(session, keyring, user.telegram_id, "Оплата этого пакета пока недоступна.")
        return
    order = original or await session.scalar(select(Order).where(Order.customer_id == user.id, Order.pack_id == pack.id,
        Order.status.in_(("queued", "creating", "pending", "invoice_unknown"))).order_by(Order.created_at.desc())
        .limit(1))
    if not order:
        order = Order(customer_id=user.id, pack_id=pack.id, kind=pack.kind, units=pack.units,
            price_cents=pack.price_cents, is_test=user.is_test,
            expires_at=utcnow() + timedelta(seconds=settings.payment_invoice_ttl_seconds))
        session.add(order)
        await session.flush()
    if not receipt:
        session.add(IdempotencyRecord(scope=scope, key=attempt, request_hash=str(pack.id),
                                      response={"order_id": order.id}))
    if order.invoice_url and order.expires_at > utcnow() and order.status == "pending":
        enqueue(session, keyring, None, user.telegram_id, "sendMessage", {
            "chat_id": user.telegram_id, "text": "Счёт готов.", "reply_markup": _invoice_markup(order.invoice_url),
        })
    else:
        send(session, keyring, user.telegram_id, "Подготавливаем или проверяем счёт. Ссылка появится здесь.")


async def list_screen(session, keyring, user, action, page):
    query = {
        "authors": select(Author).where(Author.published).order_by(Author.id),
        "reveals": select(Author).join(AuthorAccess).where(AuthorAccess.customer_id == user.id)
                                .order_by(Author.id.desc()),
        "history": select(Clip).join(ClipAccess).where(ClipAccess.customer_id == user.id)
                               .order_by(ClipAccess.accessed_at.desc(), Clip.id.desc()),
        "purchases": select(Order).where(Order.customer_id == user.id).order_by(Order.created_at.desc(), Order.id),
        "tasks": select(Task).where(Task.published).order_by(Task.id),
    }[action]
    items = list(await session.scalars(query.offset(page * PAGE).limit(PAGE + 1)))
    rows, lines = [], []
    for item in items[:PAGE]:
        if action == "authors":
            rows.append([(item.teaser[:48], f"author:{item.id}")])
        elif action == "reveals":
            rows.append([(item.name[:48], f"author:{item.id}")])
        elif action == "history":
            rows.append([(item.title[:48], f"clip:{item.id}")])
        elif action == "purchases":
            state = {"paid": "Оплачен", "expired": "Истёк", "cancelled": "Отменён"}.get(item.status, "На проверке")
            lines.append(f"{item.units} {KINDS[item.kind]} · ${usd(item.price_cents)} · {state}")
        else:
            claimed = await session.get(TaskClaim, (user.id, item.id))
            progress = min(item.target, await task_progress(session, user, item))
            lines.append(f"{escape(item.title)} · {progress}/{item.target}" + (" · получено" if claimed else ""))
            if progress == item.target and not claimed:
                rows.append([(f"Получить · {item.title[:36]}", f"claim:{item.id}")])
    title = {"authors": "Анкеты", "reveals": "Открытые анкеты", "history": "История просмотров",
             "purchases": "Мои покупки", "tasks": "Задания"}[action]
    send(session, keyring, user.telegram_id, f"<b>{title}</b>" +
        ("\n\n" + "\n".join(lines) if lines else "\n\nЗдесь пока пусто." if not rows else ""),
        [*rows, *pager(action, page, len(items))])


async def handle(session, settings, keyring, event, update):
    callback = update.get("callback_query")
    message = (callback or {}).get("message") if callback else update.get("message")
    actor = (callback or message or {}).get("from") or {}
    chat = (message or {}).get("chat") or {}
    if (chat.get("type") != "private" or type(actor.get("id")) is not int
            or not 0 < actor["id"] < 2**63 or chat.get("id") != actor["id"]):
        return
    command, _, argument = str((message or {}).get("text") or "").partition(" ")
    command = command.partition("@")[0]
    raw = (callback or {}).get("data")
    if callback:
        enqueue(session, keyring, None, actor["id"], "answerCallbackQuery", {"callback_query_id": callback["id"]})
    action, *args = raw.split(":")[1:] if isinstance(raw, str) and raw.startswith("circles:") else [
        {"/stop": "off", "/notifications": "notices", "/paysupport": "support", "/catalog": "feed",
         "/purchases": "purchases"}.get(command, "home")]
    user = await customer(session, actor, settings.payment_environment == "test", event.created_at,
                          argument.strip() if command == "/start" and not callback else "")
    value = number(args[0]) if args else 0
    if value > 2**31 - 1:
        return
    if action in {"on", "off"}:
        user.opted_in = action == "on"
        user.idle_due = utcnow() + timedelta(minutes=3) if user.opted_in else None
        user.daily_due = next_daily(utcnow()) if user.opted_in else None
        if not user.opted_in:
            await session.execute(sql_update(Outbox).where(Outbox.circles_notice, Outbox.bot_id.is_(None),
                Outbox.chat_id == user.telegram_id, Outbox.status == "pending").values(
                status="cancelled", payload_ciphertext=keyring.encrypt("{}")))
        send(session, keyring, user.telegram_id, "Уведомления включены." if user.opted_in else "Уведомления отключены.")
    elif action == "notices":
        send(session, keyring, user.telegram_id, "Напоминания и новые подборки.",
             [[("Отключить", "off")] if user.opted_in else [("Включить", "on")]])
    elif action == "support":
        name = settings.payment_support_username.lstrip("@")
        terms = settings.payment_terms_url
        send(session, keyring, user.telegram_id,
             f"Поддержка покупок · @{escape(name)}" if name else "Контакт поддержки пока недоступен.")
        if terms.startswith("https://"):
            send(session, keyring, user.telegram_id, f'<a href="{escape(terms, quote=True)}">Условия покупок</a>')
    elif action == "next" or action in {"clip", "more"} and value:
        await view(session, keyring, user, value if action == "clip" else None,
                   author_id=value if action == "more" else None)
    elif action in {"author", "reveal"} and value:
        await author_screen(session, keyring, user, value, reveal=action == "reveal")
    elif action in {"like", "dislike"} and value:
        access = await session.get(ClipAccess, (user.id, value))
        clip = await session.scalar(select(Clip).join(Author).where(Clip.id == value, *visible()))
        if access and clip:
            access.reaction = 1 if action == "like" else -1
            await session.flush()
            await clip_actions(session, keyring, user, clip)
    elif action in {"feed", "filter"}:
        if args and args[0] in {"all", "female", "male"}:
            user.gender = args[0]
        label = {"all": "Все", "female": "Женские", "male": "Мужские"}[user.gender]
        send(session, keyring, user.telegram_id, f"<b>Лента</b> · {label}", [
            [("Все", "filter:all"), ("Мужские", "filter:male"), ("Женские", "filter:female")],
            [("Следующий кружок", "next")],
        ])
    elif action == "shop" and args and args[0] in KINDS:
        await shop(session, keyring, user, args[0], min(number(args[1]), 999) if len(args) > 1 else 0)
    elif action == "buy" and value and len(args) == 2:
        await buy(session, settings, keyring, user, value, args[1])
    elif action in {"authors", "reveals", "history", "purchases", "tasks"}:
        await list_screen(session, keyring, user, action, min(value, 999))
    elif action == "claim" and value:
        await claim_task(session, keyring, user, value)
    elif action == "profile":
        invited = await session.scalar(select(func.count()).select_from(Customer).where(
            Customer.inviter_id == user.id, Customer.qualified_at.is_not(None)))
        link = f"\nhttps://t.me/{escape(settings.interface_bot_username.lstrip('@'))}?start=ref_{user.id}" if settings.interface_bot_username else ""
        send(session, keyring, user.telegram_id,
             f"<b>Профиль</b>\nПросмотры · {user.views}\nРаскрытия · {user.reveals}\nПриглашения · {invited}{link}",
             [[("История", "history:0"), ("Мои покупки", "purchases:0")],
              [("Открытые анкеты", "reveals:0")],
              [("Уведомления", "notices"), ("Поддержка", "support")]])
    elif not callback and settings.legal_documents_enabled and command in LEGAL_COMMANDS:
        if command == "/help":
            text = legal_document_links()
        else:
            title, url = LEGAL_DOCUMENTS[command]
            if command == "/terms" and settings.payment_terms_url.startswith("https://"):
                url = settings.payment_terms_url
            text = f'<a href="{escape(url, quote=True)}">{escape(title)}</a>'
        send(session, keyring, user.telegram_id, text)
    else:
        if command == "/start" and settings.circles_sticker_file_id:
            enqueue(session, keyring, None, user.telegram_id, "sendSticker",
                    {"chat_id": user.telegram_id, "sticker": settings.circles_sticker_file_id})
        icon = DEFAULT_OWNER_ICONS["program"]
        send(session, keyring, user.telegram_id, f'<tg-emoji emoji-id="{icon}">🎬</tg-emoji> <b>Кружочки</b>'
             "\n\nОткройте ленту или выберите пакет в магазине.")


async def delivery_media(session, settings, chat_id, payload):
    from .models import Media

    return await session.scalar(select(Media).join(Clip, Clip.media_id == Media.id).join(Author)
        .join(ClipAccess, ClipAccess.clip_id == Clip.id).join(Customer, Customer.id == ClipAccess.customer_id)
        .where(Clip.id == payload.get("circles_clip_id"), Customer.id == payload.get("customer_id"),
            Customer.telegram_id == chat_id, Customer.is_test == (settings.payment_environment == "test")))
