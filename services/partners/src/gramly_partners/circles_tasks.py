"""Subscription tasks: Telegram reads outside transactions and one grant per channel."""
import asyncio
import json
import re
from datetime import datetime
from html import escape
from uuid import uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from .circles_models import Customer, Task, TaskChannel, TaskChannelClaim, TaskClaim, TaskJoinRequest
from .circles_ui import emoji, markup
from .models import InboxEvent, utcnow
from .required_channel import member_allowed
from .telegram import TelegramError

PAGE = 10
SOURCE = "operation:circles_task_check:"


def channel_reference(value, channel_id=None):
    value = str(value or "").strip()
    public = re.fullmatch(r"(?:https://t\.me/|@)([A-Za-z][A-Za-z0-9_]{3,31})/?", value)
    if public:
        return "@" + public[1], "https://t.me/" + public[1]
    if re.fullmatch(r"https://t\.me/(?:\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+)/?", value):
        if type(channel_id) is not int or not -(2**63) < channel_id < 0:
            raise ValueError("Для закрытого канала выберите канал бота или укажите его ID")
        return channel_id, value.rstrip("/")
    raise ValueError("Укажите ссылку https://t.me/канал или приглашение в закрытый канал")


async def inspect_channel(telegram, settings, channel_url, channel_id=None):
    reference, url = channel_reference(channel_url, channel_id)
    result = {"channel_id": channel_id, "channel_url": url, "title": "Подписка на канал",
              "username": None, "channel_bot_id": settings.interface_bot_id,
              "channel_check_status": "unavailable", "channel_checked_at": utcnow().isoformat()}
    try:
        async with asyncio.timeout(8):
            chat = await telegram.call(settings.interface_bot_token, "getChat", {"chat_id": reference})
            if (not isinstance(chat, dict) or chat.get("type") != "channel"
                    or type(chat.get("id")) is not int or chat["id"] >= 0):
                raise ValueError("Задание должно вести на Telegram-канал")
            if channel_id is not None and chat["id"] != channel_id:
                raise ValueError("Ссылка и ID относятся к разным каналам")
            result.update(channel_id=chat["id"], title=str(chat.get("title") or "Канал")[:128],
                          username=chat.get("username"))
            member = await telegram.call(settings.interface_bot_token, "getChatMember",
                {"chat_id": chat["id"], "user_id": settings.interface_bot_id})
            result["channel_check_status"] = "ready" if isinstance(member, dict) and member.get("status") == "administrator" else "not_admin"
    except (TelegramError, TimeoutError):
        pass
    return result


async def remember_channel(session, settings, result, is_test):
    if not result.get("channel_id"):
        return False
    at = datetime.fromisoformat(result["channel_checked_at"])
    ready = result["channel_check_status"] == "ready"
    written = await session.scalar(insert(TaskChannel).values(interface_bot_id=settings.interface_bot_id,
        is_test=is_test, channel_id=result["channel_id"], title=result["title"], username=result.get("username"),
        admin_ready=ready, checked_at=at)
        .on_conflict_do_update(index_elements=[TaskChannel.interface_bot_id, TaskChannel.is_test, TaskChannel.channel_id],
            set_={"title": result["title"], "username": result.get("username"),
                  "admin_ready": ready, "checked_at": at},
            where=or_(TaskChannel.checked_at < at,
                and_(TaskChannel.checked_at == at, or_(TaskChannel.admin_ready, not ready))))
        .returning(TaskChannel.channel_id))
    return written is not None


async def process_channel_update(session, settings, keyring, event, payload):
    request = payload.get("chat_join_request")
    if isinstance(request, dict):
        if (getattr(event, "interface_bot_id", None) != settings.interface_bot_id
                or getattr(event, "source_key", None) not in {"owner", f"owner:{settings.interface_bot_id}"}):
            return True
        chat, sender, date = request.get("chat", {}), request.get("from", {}), request.get("date")
        if (not isinstance(chat, dict) or not isinstance(sender, dict) or chat.get("type") != "channel"
                or type(chat.get("id")) is not int or not -(2**63) < chat["id"] < 0
                or type(sender.get("id")) is not int or not 0 < sender["id"] < 2**63
                or type(date) is not int or not 0 < date < 253402300799):
            return True
        realm = settings.payment_environment == "test"
        user_id = await session.scalar(select(Customer.id).where(Customer.telegram_id == sender["id"],
            Customer.is_test == realm, Customer.interface_bot_id == settings.interface_bot_id))
        active = await session.scalar(select(Task.id).where(Task.kind == "channel", Task.published,
            Task.channel_id == chat["id"], Task.is_test == realm,
            Task.channel_bot_id == settings.interface_bot_id).limit(1)) if user_id else None
        if active is not None:
            await session.execute(insert(TaskJoinRequest).values(interface_bot_id=settings.interface_bot_id,
                is_test=realm, channel_id=chat["id"], customer_id=user_id,
                requested_at=datetime.fromtimestamp(date, tz=utcnow().tzinfo)).on_conflict_do_nothing())
        return True
    change = payload.get("my_chat_member")
    if not isinstance(change, dict):
        return False
    if getattr(event, "interface_bot_id", None) != settings.interface_bot_id:
        return True
    chat, member = change.get("chat", {}), change.get("new_chat_member", {})
    if (chat.get("type") != "channel" or type(chat.get("id")) is not int
            or member.get("user", {}).get("id") != settings.interface_bot_id):
        return True
    is_test = settings.payment_environment == "test"
    at = (datetime.fromtimestamp(change["date"], tz=utcnow().tzinfo)
          if type(change.get("date")) is int and 0 <= change["date"] < 253402300799 else event.created_at)
    saved = await session.get(TaskChannel, (settings.interface_bot_id, is_test, chat["id"]), with_for_update=True)
    if saved and saved.checked_at > at:
        return True
    status = "ready" if member.get("status") == "administrator" else "not_admin"
    result = {"channel_id": chat["id"], "title": str(chat.get("title") or "Канал")[:128],
              "username": chat.get("username"), "channel_check_status": status, "channel_checked_at": at.isoformat()}
    if not await remember_channel(session, settings, result, is_test):
        return True
    await session.execute(update(Task).where(Task.kind == "channel", Task.channel_id == chat["id"],
        Task.is_test == is_test, Task.channel_bot_id == settings.interface_bot_id).values(
            channel_check_status=status, channel_checked_at=at))
    return True


async def claimed_channel(session, user, channel_id):
    return await session.get(TaskChannelClaim, (user.id, channel_id))


async def show_tasks(session, settings, keyring, user, page=0):
    from .circles_bot import send
    rows = list(await session.scalars(select(Task).where(Task.kind == "channel", Task.published,
        Task.is_test == user.is_test).order_by(Task.id.desc()).offset(min(page, 1999) * PAGE).limit(PAGE + 1)))
    claims = set(await session.scalars(select(TaskChannelClaim.channel_id).where(
        TaskChannelClaim.customer_id == user.id, TaskChannelClaim.channel_id.in_([t.channel_id for t in rows])))) if rows else set()
    buttons = [[(f"{'✓ ' if t.channel_id in claims else ''}{t.title[:35]} · +{t.reward} просмотров", f"task:{t.id}", "tasks", None)] for t in rows[:PAGE]]
    navigation = []
    if page:
        navigation.append(("Назад", f"tasks:{page - 1}"))
    if len(rows) > PAGE:
        navigation.append(("Дальше", f"tasks:{page + 1}"))
    if navigation:
        buttons.append(navigation)
    send(session, keyring, user.telegram_id, f"{emoji('tasks')} <b>Задания</b>\n\n"
        "Подпишись на канал и получи бесплатные просмотры. Если вход по заявке — достаточно её отправить. "
        "Награда за каждый канал выдаётся один раз."
        + ("\n\nСейчас активных заданий нет. Загляни позже." if not rows else ""), buttons)


async def show_task(session, settings, keyring, user, task_id):
    from .circles_analytics import stage
    from .circles_bot import send
    task = await session.get(Task, task_id)
    if not task or task.kind != "channel" or not task.published or task.is_test != user.is_test:
        send(session, keyring, user.telegram_id, "Это задание больше недоступно.", [[("Все задания", "tasks:0")]])
        return
    stage(session, user, "task_open", task_id=task.id)
    done = await claimed_channel(session, user, task.channel_id)
    text = f"{emoji('tasks')} <b>{escape(task.title)}</b>\n\nПодпишись на канал и получи <b>{task.reward} бесплатных просмотров</b>."
    text += "\nЕсли вход по заявке — отправь её и нажми «Проверить подписку». Ждать одобрения не нужно."
    buttons = [[("Открыть канал", task.channel_url, "invite", None)]]
    if done:
        text += "\n\n✓ Награда за этот канал уже получена."
    elif task.channel_check_status == "not_admin" or task.channel_bot_id != settings.interface_bot_id:
        text += "\n\nПроверка канала временно недоступна. Администратор уже видит статус."
    else:
        buttons.append([("Проверить подписку", f"claim:{task.id}", "tasks", "success")])
    buttons.append([("Все задания", "tasks:0")])
    send(session, keyring, user.telegram_id, text, buttons)


async def queue_check(session, settings, keyring, user, task_id):
    from .circles_analytics import stage
    from .circles_bot import send
    task = await session.get(Task, task_id)
    if (not task or task.kind != "channel" or not task.published or task.is_test != user.is_test
            or task.channel_bot_id != settings.interface_bot_id or task.channel_check_status == "not_admin"):
        await show_task(session, settings, keyring, user, task_id)
        return
    if await claimed_channel(session, user, task.channel_id):
        await show_task(session, settings, keyring, user, task_id)
        return
    source = f"{SOURCE}{settings.interface_bot_id}:{user.id}"
    pending = await session.scalar(select(InboxEvent.id).where(InboxEvent.source_key == source,
        InboxEvent.status.in_(("pending", "processing"))).limit(1))
    if pending:
        send(session, keyring, user.telegram_id, "Проверяем подписку. Это займёт несколько секунд.", [[("Все задания", "tasks:0")]])
        return
    payload = {"kind": "circles_task_check", "task_id": task.id, "customer_id": user.id,
        "task_revision": task.revision, "channel_id": task.channel_id,
        "interface_bot_id": settings.interface_bot_id, "is_test": user.is_test}
    row = InboxEvent(source_key=source, update_id=uuid4().int % (2**63), actor_telegram_id=user.telegram_id,
        interface_bot_id=settings.interface_bot_id, payload_ciphertext=keyring.encrypt(json.dumps(payload)))
    session.add(row)
    await session.flush()
    stage(session, user, "task_check", task_id=task.id)
    send(session, keyring, user.telegram_id, "Проверяем подписку. Это займёт несколько секунд.", [[("Все задания", "tasks:0")]])
    user.screen = {**user.screen, "task_check_operation": row.id}


async def tasks_operation_preflight(sessions, settings, telegram, keyring, identifier, lease):
    async with sessions() as session:
        row = await session.scalar(select(InboxEvent).where(InboxEvent.id == identifier, InboxEvent.lease_token == lease))
        if not row or not row.source_key.startswith(SOURCE):
            return None
        payload = json.loads(keyring.decrypt(row.payload_ciphertext))
        task = await session.get(Task, payload.get("task_id"))
        user = await session.get(Customer, payload.get("customer_id"))
        valid = (settings.circles_tasks_enabled and task and user and task.published
            and task.kind == "channel" and task.is_test == user.is_test == (settings.payment_environment == "test")
            and task.revision == payload.get("task_revision") and task.channel_id == payload.get("channel_id")
            and payload.get("interface_bot_id") == settings.interface_bot_id == row.interface_bot_id == user.interface_bot_id)
        if not valid:
            return {"task_check": "unavailable"}
        channel_id, telegram_id, customer_id = task.channel_id, user.telegram_id, user.id
    try:
        async with asyncio.timeout(8):
            bot = await telegram.call(settings.interface_bot_token, "getChatMember", {"chat_id": channel_id, "user_id": settings.interface_bot_id})
            if not isinstance(bot, dict) or bot.get("status") != "administrator":
                return {"task_check": "not_admin"}
            member = await telegram.call(settings.interface_bot_token, "getChatMember", {"chat_id": channel_id, "user_id": telegram_id})
            if not isinstance(member, dict) or not isinstance(member.get("status"), str):
                return {"task_check": "unavailable"}
            if member_allowed(member["status"], bool(member.get("is_member"))):
                return {"task_check": "subscribed"}
            if member["status"] == "left":
                async with sessions() as session:
                    proof = await session.get(TaskJoinRequest, (settings.interface_bot_id,
                        settings.payment_environment == "test", channel_id, customer_id))
                if proof is not None:
                    return {"task_check": "pending_request"}
            return {"task_check": "not_subscribed"}
    except (TelegramError, TimeoutError):
        return {"task_check": "unavailable"}


async def process_task_operation(session, settings, keyring, row, payload, probe):
    if not row.source_key.startswith(SOURCE):
        return False
    from .circles_analytics import stage
    from .circles_bot import send
    from .payments import enqueue
    user = await session.get(Customer, payload.get("customer_id"), with_for_update=True)
    task = await session.get(Task, payload.get("task_id"), with_for_update=True)
    session.info["transport_settings"] = settings
    session.info["circles_analytics_enabled"] = settings.circles_analytics_enabled
    session.info["circles_analytics_source"] = f"task:{row.id}"
    result = (probe or {}).get("task_check", "unavailable")
    valid = (settings.circles_tasks_enabled and user and task and task.kind == "channel" and task.published
        and task.revision == payload.get("task_revision") and task.channel_id == payload.get("channel_id")
        and task.channel_bot_id == settings.interface_bot_id and task.channel_check_status != "not_admin"
        and task.is_test == user.is_test == (settings.payment_environment == "test")
        and payload.get("interface_bot_id") == settings.interface_bot_id == row.interface_bot_id == user.interface_bot_id)
    granted = None
    if valid and result == "pending_request":
        proof = await session.get(TaskJoinRequest, (settings.interface_bot_id, user.is_test, task.channel_id, user.id))
        if proof is None:
            result = "not_subscribed"
    if valid:
        task.channel_checked_at = utcnow()
        task.channel_check_status = ("ready" if result in {"subscribed", "pending_request", "not_subscribed"}
                                     else "not_admin" if result == "not_admin" else "unavailable")
    if valid and result in {"subscribed", "pending_request"}:
        granted = await session.scalar(insert(TaskChannelClaim).values(customer_id=user.id, channel_id=task.channel_id,
            task_id=task.id, reward=task.reward).on_conflict_do_nothing().returning(TaskChannelClaim.task_id))
        if granted is not None:
            session.add(TaskClaim(customer_id=user.id, task_id=task.id, reward_kind="views", reward=task.reward))
            user.views += task.reward
            stage(session, user, "task_complete", task_id=task.id)
        text = f"{emoji('tasks')} <b>Задание выполнено!</b>\n\nНачислено <b>{task.reward} бесплатных просмотров</b>.\nБаланс: <b>{user.views}</b>." if granted is not None else "Награда за этот канал уже получена."
    elif valid and result == "not_subscribed":
        stage(session, user, "task_error", task_id=task.id)
        text = "Подписка или заявка пока не найдена. Открой канал, подпишись или отправь заявку и повтори проверку."
    else:
        if valid:
            stage(session, user, "task_error", task_id=task.id)
        text = "Проверка подписки временно недоступна. Повтори попытку немного позже."
        if valid and result == "not_admin":
            task.channel_check_status, task.channel_checked_at = "not_admin", utcnow()
    if user and user.interface_bot_id == settings.interface_bot_id:
        buttons = [[("Смотреть кружки", "next", "watch", "success")]] if granted is not None else [[("К заданию", f"task:{task.id}")]] if task else []
        if user.screen.get("task_check_operation") == row.id:
            session.info["circles_screen"] = {"customer": user, "settings": settings, "force_send": False}
            send(session, keyring, user.telegram_id, text, buttons)
            await session.flush()
            screen = session.info["circles_screen"]["row"]
            user.screen = {**user.screen, "task_check_operation": None,
                           "pending": {"id": screen.id, "action": "task"}}
        elif granted is not None:
            enqueue(session, keyring, None, user.telegram_id, "sendMessage", {"chat_id": user.telegram_id,
                "text": text, "parse_mode": "HTML", "reply_markup": markup([[("Задания", "notice:tasks")]])})
    return True
