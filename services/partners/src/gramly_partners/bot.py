from __future__ import annotations

import html
import json
import secrets
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .config import Settings
from .crypto import TokenKeyring
from .models import (
    Faq,
    InboxEvent,
    ManagedBot,
    Outbox,
    Owner,
    OwnerState,
    Program,
    ProgramAssignment,
    StartEvent,
    utcnow,
)
from .telegram import Telegram, TelegramError
from .webhooks import TOKEN_PATTERN, actor_id

# Independent Partners registry; IDs originate from the already verified Gramly icon set.
ICONS = {"program": "5974492756494519709", "cabinet": "5974047364090957805",
         "faq": "6001517450930163276", "back": "5854967531793550989",
         "success": "6008275560495582704", "warning": "5976801477509778431"}


def button(label: str, icon: str, *, data: str | None = None, url: str | None = None) -> dict[str, Any]:
    value: dict[str, Any] = {"text": label, "icon_custom_emoji_id": ICONS[icon]}
    value.update({"web_app": {"url": url}} if url else {"callback_data": data})
    return value


def main_buttons(settings: Settings) -> dict[str, Any]:
    return {"inline_keyboard": [
        [button("Выбрать ПП", "program", data="programs")],
        [button("Личный кабинет", "cabinet", url=settings.mini_app_url)],
        [button("FAQ", "faq", data="faq")],
    ]}


def heading(title: str, icon: str, fallback: str) -> str:
    return f'<tg-emoji emoji-id="{ICONS[icon]}">{fallback}</tg-emoji> <b>{html.escape(title)}</b>'


def enqueue(session: AsyncSession, keyring: TokenKeyring, chat_id: int, message: str,
            markup: dict[str, Any] | None = None, *, bot_id: int | None = None,
            banner: str | None = None) -> None:
    payload: dict[str, Any] = {"chat_id": chat_id, "parse_mode": "HTML"}
    if banner:
        payload.update(photo=banner, caption=message)
    else:
        payload.update(text=message, link_preview_options={"is_disabled": True})
    if markup:
        payload["reply_markup"] = markup
    session.add(Outbox(bot_id=bot_id, chat_id=chat_id, method="sendPhoto" if banner else "sendMessage",
                       payload_ciphertext=keyring.encrypt(json.dumps(payload))))


def section(session: AsyncSession, keyring: TokenKeyring, chat_id: int, title: str, body: str,
            markup: dict[str, Any], footer: str = "", *, icon: str = "program", fallback: str = "🔗") -> None:
    title = title[:256]
    budget = 3800 - len((title + " · продолжение").encode("utf-16-le")) // 2 - 5
    plain = body + ("\n\n" + footer if footer else "")
    chunks, chunk, units = [], [], 0
    # Telegram counts text after entity parsing in UTF-16 units, not Python code points.
    for character in plain:
        cost = 2 if ord(character) > 0xFFFF else 1
        if units + cost > budget:
            chunks.append("".join(chunk))
            chunk, units = [], 0
        chunk.append(character)
        units += cost
    chunks.append("".join(chunk))
    for index, chunk in enumerate(chunks):
        last = index == len(chunks) - 1
        content = heading(title if index == 0 else title + " · продолжение", icon, fallback)
        content += "\n\n" + html.escape(chunk)
        enqueue(session, keyring, chat_id, content, markup if last else None)


async def registry_free(client: httpx.AsyncClient, settings: Settings, telegram_id: int) -> bool:
    if not settings.hello_registry_url or not settings.hello_registry_secret:
        raise TelegramError("registry_unconfigured", retry_after=30)
    try:
        response = await client.get(f"{settings.hello_registry_url.rstrip('/')}/{telegram_id}",
                                    headers={"X-Gramly-Registry-Secret": settings.hello_registry_secret}, timeout=2)
        body = response.json()
        if response.status_code != 200 or type(body.get("registered")) is not bool:
            raise ValueError
        return not body["registered"]
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        raise TelegramError("registry_unavailable", retry_after=30) from exc


async def connect(session: AsyncSession, settings: Settings, keyring: TokenKeyring,
                  telegram: Telegram, owner: Owner, state: OwnerState, token: str) -> None:
    program = await session.get(Program, state.program_id)
    if not program or not program.is_available or program.slug != "circles":
        enqueue(session, keyring, owner.telegram_id, "Выберите доступную программу заново.", main_buttons(settings))
        return
    try:
        me = await telegram.call(token, "getMe")
    except TelegramError as exc:
        if exc.retry_after is not None:
            raise
        enqueue(session, keyring, owner.telegram_id,
                "Не удалось проверить токен. Проверьте его в @BotFather, затем нажмите «Повторить подключение».",
                {"inline_keyboard": [[button("Повторить подключение", "program", data=f"connect:{program.id}")],
                                     [button("Меню", "back", data="menu")]]})
        return
    if not isinstance(me, dict) or type(me.get("id")) is not int or me.get("is_bot") is not True:
        raise TelegramError("invalid_bot_identity")
    bot_telegram_id = me["id"]
    if str(bot_telegram_id) == settings.interface_bot_token.split(":", 1)[0]:
        enqueue(session, keyring, owner.telegram_id, "Создайте отдельного нового бота для программы.")
        return
    # Serialize reconnects of the same Telegram identity across Partners owners.
    await session.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": bot_telegram_id})
    bot = await session.scalar(select(ManagedBot).where(ManagedBot.telegram_id == bot_telegram_id).with_for_update())
    if bot and (bot.owner_id != owner.id or bot.status not in {"error", "detached"}):
        enqueue(session, keyring, owner.telegram_id, "Этот бот уже подключён. Управляйте им в личном кабинете.", main_buttons(settings))
        return
    if not await registry_free(telegram.client, settings, bot_telegram_id):
        enqueue(session, keyring, owner.telegram_id, "Этот бот подключён к Gramly Hello. Создайте нового бота для GramlyPartners.")
        return
    info = await telegram.call(token, "getWebhookInfo")
    expected = (f"{settings.public_webhook_base_url.rstrip('/')}/webhooks/clients/{bot.id}"
                if bot and bot.webhook_secret else None)
    if info.get("url") and info["url"] != expected:
        enqueue(session, keyring, owner.telegram_id, "У бота уже настроен другой сервис. Создайте отдельного нового бота.")
        return
    if bot is None:
        bot = ManagedBot(owner_id=owner.id, telegram_id=bot_telegram_id, program_id=program.id)
        session.add(bot)
        await session.flush()
    else:
        bot.revision += 1
    bot.title = str(me.get("first_name", "Бот"))[:256]
    bot.username = str(me.get("username", ""))[:64]
    bot.token_ciphertext = keyring.encrypt(token)
    bot.webhook_secret = bot.webhook_secret or secrets.token_urlsafe(32)
    bot.program_id = program.id
    bot.status, bot.last_error_code = "connecting", None
    old = await session.scalar(select(ProgramAssignment).where(
        ProgramAssignment.bot_id == bot.id, ProgramAssignment.ended_at.is_(None)))
    from .content import record_state, release_instance
    if old and old.program_id != program.id:
        await release_instance(session, old.id)
        await session.flush()
        old = None
    if not old:
        session.add(ProgramAssignment(bot_id=bot.id, program_id=program.id))
    await record_state(session, bot, "connecting")
    session.add(InboxEvent(source_key=f"operation:{bot.id}", update_id=bot.revision,
                           bot_id=bot.id, payload_ciphertext=keyring.encrypt(json.dumps({
                               "kind": "configure", "bot_id": bot.id, "revision": bot.revision}))))
    state.step = "menu"
    state.revision += 1
    enqueue(session, keyring, owner.telegram_id,
            f"Проверяем подключение <b>{html.escape(bot.title)}</b>. Сообщим о результате здесь.")


async def owner_event(session: AsyncSession, settings: Settings, keyring: TokenKeyring,
                      telegram: Telegram, update: dict[str, Any]) -> None:
    actor = actor_id(update)
    callback = update.get("callback_query") or {}
    message = update.get("message") or callback.get("message") or {}
    chat = message.get("chat") or {}
    if actor is None or chat.get("type") != "private" or chat.get("id") != actor:
        return
    if callback.get("id"):
        session.add(Outbox(chat_id=actor, method="answerCallbackQuery", payload_ciphertext=keyring.encrypt(
            json.dumps({"callback_query_id": callback["id"]}))))
    command = str(message.get("text", "")).split(" ", 1)[0].split("@", 1)[0].lower()
    if command in {"/terms", "/paysupport", "/support"}:
        if command == "/terms" and settings.payment_terms_url:
            body = f'<b>Условия покупки</b>\n\n<a href="{html.escape(settings.payment_terms_url, quote=True)}">Открыть условия</a>'
        elif settings.payment_support_username:
            body = "<b>Поддержка оплаты</b>\n\nОбратитесь @" + html.escape(settings.payment_support_username.lstrip("@"))
        else:
            body = "<b>GramlyPartners</b>\n\nПриём новых платежей пока не настроен."
        enqueue(session, keyring, actor, body)
        return
    if actor not in settings.pilot_owner_ids:
        from .auth import staff_identity
        staff = await staff_identity(session, settings, telegram_id=actor)
        if staff and staff.permissions:
            enqueue(session, keyring, actor, heading("Команде Gramly", "cabinet", "🗂"),
                    {"inline_keyboard": [[button("Открыть кабинет", "cabinet", url=settings.mini_app_url)]]})
            return
        enqueue(session, keyring, actor, "<b>GramlyPartners</b> · закрытый тестовый доступ. Публичный запуск ещё не открыт.")
        return
    sender = (callback or message).get("from") or {}
    await session.execute(insert(Owner).values(telegram_id=actor, username=str(sender.get("username", ""))[:64],
                                              first_name=str(sender.get("first_name", ""))[:256])
                          .on_conflict_do_nothing(index_elements=["telegram_id"]))
    owner = await session.scalar(select(Owner).where(Owner.telegram_id == actor).with_for_update())
    assert owner is not None
    state = await session.get(OwnerState, owner.id)
    if state is None:
        state = OwnerState(owner_id=owner.id, step="menu", revision=1)
        session.add(state)
    value = str(message.get("text") or message.get("caption") or "")
    command = str(callback.get("data") or "")
    token_match = TOKEN_PATTERN.search(value)
    if token_match:
        if state.step == "token":
            session.add(InboxEvent(source_key=f"operation:onboard:{owner.id}", update_id=update["update_id"],
                                   actor_telegram_id=actor, payload_ciphertext=keyring.encrypt(json.dumps({
                                       "kind": "connect_token", "owner_id": owner.id,
                                       "program_id": state.program_id, "token": token_match[0]}))))
            state.step = "menu"
            state.revision += 1
            enqueue(session, keyring, actor, "Токен получен. Проверяем подключение; результат пришлём здесь.")
        else:
            enqueue(session, keyring, actor, "Сначала выберите программу, затем отправьте токен нового бота.", main_buttons(settings))
        return
    if value.startswith("/start") or command == "menu":
        state.step, state.program_id = "menu", None
        enqueue(session, keyring, actor,
                heading("GramlyPartners", "program", "🐊") + "\n\nПодключите собственного бота к партнёрской программе и управляйте им в кабинете."
                "\n\n<b>Тестовый контур</b> · оплаты и выплаты без реальных денег.", main_buttons(settings),
                banner=settings.public_webhook_base_url.rstrip("/") + "/partners/owner-banner-v1.png")
    elif command == "programs":
        programs = list(await session.scalars(select(Program).where(Program.is_available.is_(True)).order_by(Program.id)))
        categories = {program.category_slug: program.category_name for program in programs}
        markup = {"inline_keyboard": [[button(name, "program", data=f"category:{slug}")] for slug, name in categories.items()]
                  + [[button("Меню", "back", data="menu")]]}
        enqueue(session, keyring, actor, "<b>Партнёрские программы</b>\n\nВыберите категорию." if programs
                else "Пока нет доступных программ.", markup)
    elif command.startswith("category:"):
        category = command.partition(":")[2]
        programs = list(await session.scalars(select(Program).where(
            Program.is_available.is_(True), Program.category_slug == category).order_by(Program.id)))
        enqueue(session, keyring, actor, "<b>Выберите программу</b>\n\nКаждый подключённый бот работает независимо.",
                {"inline_keyboard": [[button(program.name, "program", data=f"program:{program.id}")] for program in programs]
                 + [[button("Назад", "back", data="programs")]]})
    elif command.startswith(("program:", "connect:")):
        raw_id = command.partition(":")[2]
        program = await session.get(Program, int(raw_id)) if raw_id.isdecimal() and len(raw_id) < 10 else None
        if not program or not program.is_available:
            enqueue(session, keyring, actor, "Программа недоступна. Выберите другую.", main_buttons(settings))
        elif command.startswith("program:"):
            section(session, keyring, actor, program.name, program.description,
                    {"inline_keyboard": [[button("Подключить бота", "program", data=f"connect:{program.id}")],
                                         [button("Назад", "back", data="programs")]]},
                    "Тестовый контур. Покупательские сценарии пока не запущены.")
        else:
            state.step, state.program_id = "token", program.id
            section(session, keyring, actor, "Подключение бота",
                    "Создайте нового бота в @BotFather командой /newbot и отправьте его токен сюда."
                    "\n\nСообщение с токеном удалим после получения.\n\n" + program.instructions,
                    {"inline_keyboard": [[button("Отмена", "back", data="menu")]]})
    elif command == "faq":
        rows = list(await session.scalars(select(Faq).order_by(Faq.id).limit(10)))
        content = "\n\n".join(f"{row.question[:160]}\n{row.answer[:650]}" for row in rows[:4])
        section(session, keyring, actor, "FAQ · GramlyPartners", content or "Ответы появятся здесь.",
                {"inline_keyboard": [[button("Меню", "back", data="menu")]]},
                "Полные ответы доступны в личном кабинете." if len(rows) > 4 or any(
                    len(row.question) > 160 or len(row.answer) > 650 for row in rows[:4]) else "",
                icon="faq", fallback="❔")
    else:
        enqueue(session, keyring, actor, "Выберите действие ниже.", main_buttons(settings))


async def bot_operation(session: AsyncSession, settings: Settings, keyring: TokenKeyring,
                        telegram: Telegram, event: InboxEvent, payload: dict[str, Any]) -> None:
    bot = await session.scalar(select(ManagedBot).where(ManagedBot.id == event.bot_id).with_for_update())
    if not bot or payload.get("revision") != bot.revision or not bot.token_ciphertext:
        return
    token = keyring.decrypt(bot.token_ciphertext)
    owner = await session.get(Owner, bot.owner_id)
    assert owner is not None
    expected = f"{settings.public_webhook_base_url.rstrip('/')}/webhooks/clients/{bot.id}"
    try:
        info = await telegram.call(token, "getWebhookInfo")
    except TelegramError as exc:
        if payload.get("kind") != "detach" or exc.code != "token_revoked":
            raise
        # Revoked credentials cannot clear Telegram remotely, but must be removable locally.
        info = {"url": "", "cleanup_unconfirmed": True}
    if payload.get("kind") == "detach":
        if info.get("url") == expected:
            await telegram.call(token, "deleteWebhook", {"drop_pending_updates": False})
        bot.token_ciphertext, bot.webhook_secret, bot.status = None, None, "detached"
        bot.last_error_code = "remote_cleanup_unconfirmed" if info.get("cleanup_unconfirmed") else None
        assignment = await session.scalar(select(ProgramAssignment).where(
            ProgramAssignment.bot_id == bot.id, ProgramAssignment.ended_at.is_(None)))
        if assignment:
            from .content import release_instance
            await release_instance(session, assignment.id)
        enqueue(session, keyring, owner.telegram_id,
                f"Бот <b>{html.escape(bot.title)}</b> отключён. История продаж и начислений сохранена.", main_buttons(settings))
        return
    if bot.status not in {"connecting", "active", "paused"}:
        return
    if not await registry_free(telegram.client, settings, bot.telegram_id):
        raise TelegramError("hello_bot_conflict")
    if info.get("url") and info["url"] != expected:
        raise TelegramError("foreign_webhook")
    await telegram.call(token, "setWebhook", {"url": expected, "secret_token": bot.webhook_secret,
                                            "allowed_updates": ["message", "callback_query"], "max_connections": 10})
    await telegram.call(token, "setMyCommands", {"commands": [{"command": "start", "description": "Начать"}]})
    verified = await telegram.call(token, "getWebhookInfo")
    if verified.get("url") != expected:
        raise TelegramError("webhook_unconfirmed", retry_after=10)
    if bot.status == "connecting":
        bot.status = "active"
    bot.last_error_code = None
    bot.revision += 1
    from .content import activate
    await activate(session, bot)
    enqueue(session, keyring, owner.telegram_id,
            heading(bot.title, "success", "✅") + " подключён к GramlyPartners.\n\nКонтент назначается автоматически; ход доступен в кабинете.",
            main_buttons(settings))


async def client_event(session: AsyncSession, settings: Settings, keyring: TokenKeyring,
                       event: InboxEvent, update: dict[str, Any]) -> None:
    bot = await session.get(ManagedBot, event.bot_id)
    if not bot or bot.status != "active":
        return
    from .payments import process_callback
    if await process_callback(session, settings, keyring, event, update):
        return
    message = update.get("message") or (update.get("callback_query") or {}).get("message") or {}
    chat = message.get("chat") or {}
    if chat.get("type") != "private" or type(chat.get("id")) is not int:
        return
    if str(message.get("text", "")).startswith("/start"):
        if bot.status == "active" and actor_id(update) is not None:
            instance = await session.scalar(select(ProgramAssignment).where(
                ProgramAssignment.bot_id == bot.id, ProgramAssignment.ended_at.is_(None)))
            started_at = event.created_at
            timestamp = message.get("date")
            if type(timestamp) is int and 0 < timestamp <= utcnow().timestamp() + 30:
                started_at = datetime.fromtimestamp(timestamp, UTC)
            await session.execute(insert(StartEvent).values(
                bot_id=bot.id, telegram_user_id=actor_id(update), update_id=f"telegram:{event.update_id}",
                instance_id=instance.id if instance else None,
                occurred_at=started_at, is_test=settings.payment_environment == "test",
            ).on_conflict_do_nothing(index_elements=["bot_id", "update_id"]))
        enqueue(session, keyring, chat["id"],
                "<b>GramlyPartners</b> · тестовый контур.\n\nПокупательские сценарии программы пока не запущены. "
                "Реальные оплаты недоступны.", bot_id=bot.id)
