"""Private storefront interactions, serialized on the customer's row."""
from datetime import UTC, datetime, timedelta
from html import escape
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy import update as sql_update
from sqlalchemy.dialects.postgresql import insert

from .circles_models import Author, AuthorAccess, Clip, ClipAccess, Customer, Order, Pack, Task, TaskClaim
from .circles_ui import LEGAL_DOCUMENTS, MENU_ACTIONS, emoji, legal_document_links, markup, menu
from .models import IdempotencyRecord, Outbox, utcnow
from .payments import _invoice_markup, enabled, enqueue, usd

MOSCOW = ZoneInfo("Europe/Moscow")
NOTICE_HOURS = (10, 14, 18, 22)
KINDS = {"views": "просмотров", "reveals": "раскрытий"}
PAGE = 10


def number(value: str) -> int:
    return int(value) if value.isascii() and value.isdigit() and len(value) <= 18 else 0


def send(session, keyring, buyer, text, rows=(), *, welcome=False, edit=None):
    payload = {"chat_id": buyer, "text": text, "parse_mode": "HTML"}
    if any(url in text for _, url in LEGAL_DOCUMENTS.values()):
        payload["link_preview_options"] = {"is_disabled": True}
    if welcome:
        payload["reply_markup"] = menu()
    elif rows:
        payload["reply_markup"] = markup(rows)
    if edit:
        payload["message_id"] = edit
    enqueue(session, keyring, None, buyer, "editMessageText" if edit else "sendMessage", payload)


def next_scheduled_notice(at: datetime) -> datetime:
    local = at.astimezone(MOSCOW)
    for hour in NOTICE_HOURS:
        slot = local.replace(hour=hour, minute=0, second=0, microsecond=0)
        if slot > local:
            return slot.astimezone(UTC)
    return (local.replace(hour=NOTICE_HOURS[0], minute=0, second=0, microsecond=0)
            + timedelta(days=1)).astimezone(UTC)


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
            next_notice = next_scheduled_notice(at)
            if user.daily_due is None or next_notice < user.daily_due:
                user.daily_due = next_notice
        user.username = str(actor.get("username") or "")[:64]
        user.name = " ".join(str(actor.get(key) or "") for key in ("first_name", "last_name")).strip()[:160]
        day = at.astimezone(MOSCOW).date()
        if user.visit_day is None or day > user.visit_day:
            user.streak = user.streak + 1 if user.visit_day == day - timedelta(days=1) else 1
            user.visit_day = day
    return user


async def shop(session, keyring, user, kind, page=0, note="", *, edit=None):
    packs = list(await session.scalars(select(Pack).where(Pack.published, Pack.kind == kind)
        .order_by(Pack.units).offset(page * PAGE).limit(PAGE + 1)))
    offers = [f"{p.units} {KINDS[kind]} — ${usd(p.price_cents)}" for p in packs[:PAGE]]
    rows = [[(label, f"buy:{p.id}:{uuid4().hex}")] for p, label in zip(packs[:PAGE], offers, strict=True)]
    rows.extend(pager(f"shop:{kind}", page, len(packs)))
    rows.append([
        ("Просмотры", "shop:views:0", "video", "primary" if kind == "views" else None),
        ("Узнать автора", "shop:reveals:0", "authors", "primary" if kind == "reveals" else None),
    ])
    balance = user.views if kind == "views" else user.reveals
    balance_label = "Просмотров кружков" if kind == "views" else "Раскрытий авторов"
    listing = "\n".join(f"• <b>{label}</b>" for label in offers) if offers else "Пакеты пока не опубликованы."
    text = f"{emoji('shop')} <b>Магазин</b>\n\n{emoji('balance')} {balance_label}: <b>{balance}</b>"
    if note:
        text += f"\n{note}"
    send(session, keyring, user.telegram_id, f"{text}\n\n{listing}\n\nОплата через Crypto Pay.\n{legal_document_links()}", rows, edit=edit)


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
    send(session, keyring, user.telegram_id,
         f"{emoji('video')} <b>Кружок от автора</b>\n{escape(clip.title)}")
    enqueue(session, keyring, None, user.telegram_id, "sendVideoNote", {
        "chat_id": user.telegram_id, "circles_clip_id": clip.id, "customer_id": user.id,
        "reply_markup": await clip_markup(session, user, clip, access.reaction),
    })


async def clip_markup(session, user, clip, reaction):
    counts = dict((await session.execute(select(ClipAccess.reaction, func.count()).where(
        ClipAccess.clip_id == clip.id, ClipAccess.reaction != 0).group_by(ClipAccess.reaction))).all())
    author_access = await session.get(AuthorAccess, (user.id, clip.author_id))
    return markup([
        [(str(counts.get(1, 0)), f"like:{clip.id}", "like", "primary" if reaction == 1 else None),
         (str(counts.get(-1, 0)), f"dislike:{clip.id}", "dislike", "primary" if reaction == -1 else None)],
        [("Анкета автора" if author_access else "Узнать автора", f"author:{clip.author_id}",
          "authors" if author_access else "lock", None)],
        [("Кружки автора", f"more:{clip.author_id}")],
        [("Следующий кружок", "next", "next", "success")],
    ])


async def author_screen(session, keyring, user, author_id, *, reveal=False, page=None):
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
    clips = await session.scalar(select(func.count()).select_from(Clip).join(Author)
        .where(Clip.author_id == author.id, *visible()))
    text = f"{emoji('authors')} <b>Анкета автора</b>\n\n"
    text += f"<b>{escape(author.name)}</b>\n{escape(author.profile)}" if access else escape(author.teaser)
    text += f"\n\n{emoji('video')} <b>Кружков у автора:</b> {clips}"
    rows = [] if access else [[("Узнать автора", f"reveal:{author.id}", "authors", "success")]]
    if not access:
        text += f"\n\n{emoji('info')} <i>Полная анкета стоит одно раскрытие.</i>"
    rows.append([("Кружки автора", f"more:{author.id}")])
    if page is not None:
        rows.append([("Следующий профиль", f"authors:{page}", "next", None)])
    send(session, keyring, user.telegram_id, text, rows)


async def browse_authors(session, keyring, user, page):
    ids = list(await session.scalars(select(Author.id).where(Author.published)
        .order_by(Author.id).offset(page).limit(2)))
    if not ids:
        send(session, keyring, user.telegram_id, f"{emoji('authors')} <b>Анкеты</b>\n\nАнкет пока нет.")
        return
    next_page = page + 1 if len(ids) == 2 else 0 if page else None
    await author_screen(session, keyring, user, ids[0], page=next_page)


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
        if action == "reveals":
            rows.append([(item.name[:48], f"author:{item.id}")])
        elif action == "history":
            rows.append([(item.title[:48], f"clip:{item.id}")])
        elif action == "purchases":
            state = {"paid": "Оплачен", "expired": "Истёк", "cancelled": "Отменён"}.get(item.status, "На проверке")
            lines.append(f"{item.units} {KINDS[item.kind]} · ${usd(item.price_cents)} · {state}")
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
    callback = update.get("callback_query")
    message = (callback or {}).get("message") if callback else update.get("message")
    actor = (callback or message or {}).get("from") or {}
    chat = (message or {}).get("chat") or {}
    if (chat.get("type") != "private" or type(actor.get("id")) is not int
            or not 0 < actor["id"] < 2**63 or chat.get("id") != actor["id"]):
        return
    message_text = str((message or {}).get("text") or "").strip()
    command, _, argument = message_text.partition(" ")
    command = command.partition("@")[0]
    raw = (callback or {}).get("data")
    callback_message_id = (message or {}).get("message_id") if callback else None
    if callback:
        enqueue(session, keyring, None, actor["id"], "answerCallbackQuery", {"callback_query_id": callback["id"]})
    if isinstance(raw, str) and raw.startswith("circles:"):
        action, *args = raw.split(":")[1:]
    else:
        route = MENU_ACTIONS.get(message_text.casefold()) or {
            "/paysupport": "support",
            "/catalog": "feed", "/purchases": "purchases",
        }.get(command, "home")
        action, *args = route.split(":")
    user = await customer(session, actor, settings.payment_environment == "test", event.created_at,
                          argument.strip() if command == "/start" and not callback else "")
    value = number(args[0]) if args else 0
    if value > 2**31 - 1:
        return
    if action == "notices" and args in (["on"], ["off"]):
        user.opted_in = args == ["on"]
        user.idle_due = utcnow() + timedelta(minutes=3) if user.opted_in else None
        user.daily_due = next_scheduled_notice(utcnow()) if user.opted_in else None
        if not user.opted_in:
            await session.execute(sql_update(Outbox).where(Outbox.circles_notice, Outbox.bot_id.is_(None),
                Outbox.chat_id == user.telegram_id, Outbox.status == "pending").values(
                status="cancelled", payload_ciphertext=keyring.encrypt("{}")))
        send(session, keyring, user.telegram_id, "Уведомления включены." if user.opted_in else "Уведомления отключены.")
    elif action == "notices":
        hours = ", ".join(f"{hour}:00" for hour in NOTICE_HOURS)
        send(session, keyring, user.telegram_id,
             f"<b>Уведомления</b>\n\nНапоминание через 3 минуты бездействия. "
             f"Уведомления по расписанию — {hours} по Москве.",
             [[("Отключить", "notices:off")] if user.opted_in else [("Включить", "notices:on")]])
    elif action == "support":
        name = settings.payment_support_username.lstrip("@")
        contact = f"Поддержка покупок · @{escape(name)}" if name else "Контакт поддержки пока недоступен."
        send(session, keyring, user.telegram_id, f"{contact}\n\n{legal_document_links()}")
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
            if callback_message_id:
                enqueue(session, keyring, None, user.telegram_id, "editMessageReplyMarkup", {
                    "chat_id": user.telegram_id, "message_id": callback_message_id,
                    "reply_markup": await clip_markup(session, user, clip, access.reaction),
                })
    elif action in {"feed", "filter"}:
        if args and args[0] in {"all", "female", "male"}:
            user.gender = args[0]
        labels = (("all", "Любые", "invite"), ("male", "Мужские", "male"), ("female", "Женские", "female"))
        active = next(label for gender, label, _ in labels if gender == user.gender)
        filters = [(("• " if gender == user.gender else "") + label, f"filter:{gender}", icon, None)
                   for gender, label, icon in labels]
        send(session, keyring, user.telegram_id,
             f"{emoji('feed')} <b>Настройка ленты</b>\n\nПол: <b>{active}</b>",
             [filters, [("Закрыть", "close")]], edit=callback_message_id if action == "filter" else None)
    elif action == "close":
        if callback_message_id:
            enqueue(session, keyring, None, user.telegram_id, "deleteMessage",
                    {"chat_id": user.telegram_id, "message_id": callback_message_id})
    elif action == "reminder":
        send(session, keyring, user.telegram_id, "Продолжим просмотр?",
             [[("Смотреть кружки", "next", "watch", "success")]])
    elif action == "authors":
        await browse_authors(session, keyring, user, min(value, 9_999))
    elif action == "shop" and args and args[0] in KINDS:
        await shop(session, keyring, user, args[0], min(number(args[1]), 999) if len(args) > 1 else 0,
                   edit=callback_message_id)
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
                 f"{emoji('tasks')} <b>{escape(task.title)}</b>\n\nПрогресс: <b>{progress}/{task.target}</b>\n"
                 f"Награда: {task.reward} {KINDS[task.reward_kind]}" + (" · получена" if done else ""),
                 [[("Задания", "tasks:0")]])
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
              [("Открытые анкеты", "reveals:0"), ("Уведомления", "notices")],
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
        if action == "rules":
            details += f"\n\n{legal_document_links()}"
        send(session, keyring, user.telegram_id,
             f"{emoji('info')} <b>{'FAQ' if action == 'faq' else 'Правила'}</b>\n\n{details}")
    elif not callback and command == "/help":
        send(session, keyring, user.telegram_id, f"<b>Документы</b>\n\n{legal_document_links()}")
    elif not callback and command in LEGAL_DOCUMENTS:
        send(session, keyring, user.telegram_id, legal_document_links(command))
    else:
        if command == "/start" and settings.circles_sticker_file_id:
            enqueue(session, keyring, None, user.telegram_id, "sendSticker",
                    {"chat_id": user.telegram_id, "sticker": settings.circles_sticker_file_id})
        name = escape(str(actor.get("first_name") or "")[:128])
        footer = ""
        if command == "/start" and not callback:
            if user.opted_in:
                footer += "\n\nНапоминания включены. Настроить их можно в разделе «Профиль → Уведомления»."
            footer += f"\n\n{legal_document_links()}"
        greeting = f'Привет, <a href="tg://user?id={user.telegram_id}">{name}</a>!' if name else "Привет!"
        send(session, keyring, user.telegram_id,
             f"{emoji('welcome')} <b>{greeting} Я — бот «Кружочки»</b>\n\n"
             f"{emoji('video')} <i>Смотри кружки и открывай анкеты авторов</i>\n"
             f"{emoji('see')} <i>Первый просмотр списывает один просмотр, повторный бесплатный</i>\n"
             f"{emoji('react')} <i>Ставь реакции и находи интересных авторов</i>\n\n"
             f"<b>Хочешь начать?</b>\nНажми «Смотреть кружки» в меню {emoji('down')}{footer}", welcome=True)



async def delivery_media(session, settings, chat_id, payload):
    from .models import Media

    return await session.scalar(select(Media).join(Clip, Clip.media_id == Media.id).join(Author)
        .join(ClipAccess, ClipAccess.clip_id == Clip.id).join(Customer, Customer.id == ClipAccess.customer_id)
        .where(Clip.id == payload.get("circles_clip_id"), Customer.id == payload.get("customer_id"),
            Customer.telegram_id == chat_id, Customer.is_test == (settings.payment_environment == "test")))
