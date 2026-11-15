from __future__ import annotations

import html
import json
import secrets
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .config import DEFAULT_OWNER_ICONS, Settings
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

ICONS = DEFAULT_OWNER_ICONS
LEGAL_DOCUMENTS = {
    "/privacy": ("Политика конфиденциальности", "https://partners.gramly.tech/partners/privacy.html"),
    "/terms": ("Пользовательское соглашение", "https://partners.gramly.tech/partners/terms.html"),
}
LEGAL_COMMANDS = {*LEGAL_DOCUMENTS, "/help"}
SUPPORT_URL = "https://t.me/gramlysup"

# Each task carries its own verified semantic registry; no shared mutable theme.
_icons: ContextVar[dict[str, str] | None] = ContextVar("partners_owner_icons", default=None)


def button(label: str, icon: str, *, data: str | None = None, url: str | None = None,
           web_app: str | None = None) -> dict[str, Any]:
    value: dict[str, Any] = {"text": label}
    if emoji_id := (_icons.get() or {}).get(icon):
        value["icon_custom_emoji_id"] = emoji_id
    value.update({"web_app": {"url": web_app}} if web_app else {"url": url} if url else {"callback_data": data})
    return value


def main_buttons(settings: Settings) -> dict[str, Any]:
    _icons.set(settings.owner_premium_emoji)
    rows = [[button("Выбрать программу", "program", data="programs")],
            [button("Личный кабинет", "cabinet", web_app=settings.mini_app_url)],
            [button("Помощь и FAQ", "faq", data="faq")]]
    if settings.legal_documents_enabled:
        rows.append([button("Поддержка", "faq", url=SUPPORT_URL)])
    products = []
    for label, username, icon in (("Gramly Hello", settings.hello_bot_username, "hello"),
                                  ("Gramly View", settings.view_bot_username, "view")):
        if username:
            products.append(button(label, icon, url=f"https://t.me/{username.lstrip('@')}?start=from_partners"))
    if products:
        rows.append(products)
    return {"inline_keyboard": rows}


def heading(title: str, icon: str, fallback: str) -> str:
    prefix = f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji> ' if (emoji_id := (_icons.get() or {}).get(icon)) else ""
    return f'{prefix}<b>{html.escape(title)}</b>'


def owner_message_command(update: dict[str, Any]) -> str:
    message = update.get("message") or {}
    return str(message.get("text", "")).split(" ", 1)[0].split("@", 1)[0].lower()


def legal_document_links() -> str:
    return "\n".join(f'<a href="{url}">{title}</a>' for title, url in LEGAL_DOCUMENTS.values())


def enqueue(session: AsyncSession, keyring: TokenKeyring, chat_id: int, message: str,
            markup: dict[str, Any] | None = None, *, bot_id: int | None = None,
            banner: str | None = None, standalone: bool = False) -> None:
    from .owner_ui import stage_screen
    if bot_id is None and not standalone:
        stage_screen(session, keyring, chat_id, message, markup)
        return
    payload = {"chat_id": chat_id, "text": message, "parse_mode": "HTML",
               "link_preview_options": {"is_disabled": True}}
    if markup:
        payload["reply_markup"] = markup
    session.add(Outbox(bot_id=bot_id, chat_id=chat_id, method="sendMessage",
                       payload_ciphertext=keyring.encrypt(json.dumps(payload))))


def section(session: AsyncSession, keyring: TokenKeyring, chat_id: int, title: str, body: str,
            markup: dict[str, Any], footer: str = "", *, icon: str = "program", fallback: str = "🔗") -> None:
    from .owner_ui import section_pages, stage_screen
    pages = section_pages(title, body, footer)
    pages = [page.replace(f"<b>{html.escape(title[:256])}</b>", heading(title[:256], icon, fallback), 1)
             for page in pages]
    stage_screen(session, keyring, chat_id, pages[0], markup, pages=pages)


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
                  telegram: Telegram, owner: Owner, state: OwnerState, token: str,
                  probe: dict[str, Any] | None = None) -> None:
    _icons.set(settings.owner_premium_emoji)
    program = await session.get(Program, state.program_id)
    if not program or not program.is_available or program.slug != "circles":
        enqueue(session, keyring, owner.telegram_id, "Выберите доступную программу заново.", main_buttons(settings))
        return
    try:
        if probe and probe.get("error"):
            raise probe["error"]
        me = probe["me"] if probe else await telegram.call(token, "getMe")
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
    if not (probe["registry_free"] if probe else await registry_free(telegram.client, settings, bot_telegram_id)):
        enqueue(session, keyring, owner.telegram_id, "Этот бот подключён к Gramly Hello. Создайте нового бота для GramlyPartners.")
        return
    info = probe["webhook"] if probe else await telegram.call(token, "getWebhookInfo")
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
                               "kind": "configure", "bot_id": bot.id, "revision": bot.revision,
                               "request_id": session.info.get("owner_ui_request_id"),
                               "started_at": session.info.get("owner_operation_started_at")}))))
    state.step = "menu"
    state.revision += 1
    enqueue(session, keyring, owner.telegram_id,
            f"Проверяем подключение <b>{html.escape(bot.title)}</b>. Сообщим о результате здесь.")


async def _owner_event(session: AsyncSession, settings: Settings, keyring: TokenKeyring,
                      telegram: Telegram, update: dict[str, Any], membership: dict[str, Any] | None = None) -> None:
    _icons.set(settings.owner_premium_emoji)
    actor = actor_id(update)
    callback = update.get("callback_query") or {}
    message = update.get("message") or callback.get("message") or {}
    chat = message.get("chat") or {}
    if actor is None or chat.get("type") != "private" or chat.get("id") != actor:
        return
    if callback.get("id"):
        session.add(Outbox(chat_id=actor, method="answerCallbackQuery", payload_ciphertext=keyring.encrypt(
            json.dumps({"callback_query_id": callback["id"]}))))
    command = owner_message_command(update)
    if settings.legal_documents_enabled and command in LEGAL_COMMANDS:
        if command == "/help":
            body = "<b>Помощь · Gramly Partners</b>\n\n" + legal_document_links()
        else:
            title, url = LEGAL_DOCUMENTS[command]
            body = f'<a href="{url}">{title}</a>'
            if command == "/terms" and settings.payment_terms_url and settings.payment_terms_url != url:
                purchase_url = html.escape(settings.payment_terms_url, quote=True)
                body += f'\n<a href="{purchase_url}">Условия покупки</a>'
        enqueue(session, keyring, actor, body,
                {"inline_keyboard": [[button("Поддержка", "faq", url=SUPPORT_URL)]]}, standalone=True)
        return
    if command in {"/terms", "/paysupport", "/support"}:
        from .owner_ui import owner_state
        session.info["owner_ui_state"] = await owner_state(session, actor, lock=True)
        if command == "/terms" and settings.payment_terms_url:
            body = f'<b>Условия покупки</b>\n\n<a href="{html.escape(settings.payment_terms_url, quote=True)}">Открыть условия</a>'
        elif settings.payment_support_username:
            body = "<b>Поддержка оплаты</b>\n\nОбратитесь @" + html.escape(settings.payment_support_username.lstrip("@"))
        else:
            body = "<b>GramlyPartners</b>\n\nПриём новых платежей пока не настроен."
        enqueue(session, keyring, actor, body)
        return
    if not settings.owner_allowed(actor):
        body = "<b>GramlyPartners</b> · закрытый тестовый доступ. Публичный запуск ещё не открыт."
        markup = None
        if settings.legal_documents_enabled:
            body += "\n\n" + legal_document_links()
            markup = {"inline_keyboard": [[button("Поддержка", "faq", url=SUPPORT_URL)]]}
        enqueue(session, keyring, actor, body, markup)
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
    from .owner_ui import save_ui, screen_payload, ui_data
    session.info["owner_ui_state"] = state
    if membership is not None and not membership["allowed"]:
        from .required_channel import gate_screen
        body, markup = gate_screen(settings, membership)
        if settings.legal_documents_enabled:
            body += "\n\n" + legal_document_links()
            markup["inline_keyboard"].append([button("Поддержка", "faq", url=SUPPORT_URL)])
        enqueue(session, keyring, actor, body, markup)
        return
    value = str(message.get("text") or message.get("caption") or "")
    command = str(callback.get("data") or "")
    if callback:
        ui = ui_data(state)
        decoded = (ui.get("actions") or {}).get(command)
        if decoded is not None and message.get("message_id") == ui.get("message_id"):
            command = decoded
            if command.startswith("page:"):
                raw_page = command.partition(":")[2]
                if raw_page.isdecimal():
                    ui["page"] = min(int(raw_page), len(ui.get("pages") or [""]) - 1)
                    ui["revision"] = secrets.token_hex(6)
                    payload = screen_payload(state, actor, ui)
                    from .owner_ui import RENDER_METHOD
                    session.add(Outbox(chat_id=actor, method=RENDER_METHOD,
                                       payload_ciphertext=keyring.encrypt(json.dumps(payload))))
                return
        elif (command not in {"menu", "programs", "faq", "required-channel:check"}
              and not (command == "documents" and settings.legal_documents_enabled)
              and not command.startswith(("category:", "program:"))
              and not (not settings.owner_ui_enabled and not ui.get("revision") and command.startswith("connect:"))):
            # Legacy menus may navigate; old connection buttons can never change a form.
            enqueue(session, keyring, actor,
                    "Этот экран устарел. Выберите действие в актуальном меню.", main_buttons(settings))
            return
    session.info["owner_ui_route"] = command or "menu"
    token_match = TOKEN_PATTERN.search(value)
    if token_match:
        if state.step == "token":
            session.info["owner_ui_route"] = "connecting"
            request_id = session.info["owner_ui_request_id"] = secrets.token_hex(12)
            session.add(InboxEvent(source_key=f"operation:onboard:{owner.id}", update_id=update["update_id"],
                                   actor_telegram_id=actor, payload_ciphertext=keyring.encrypt(json.dumps({
                                       "kind": "connect_token", "owner_id": owner.id,
                                       "program_id": state.program_id, "token": token_match[0], "request_id": request_id,
                                       "started_at": session.info.get("owner_event_created_at")}))))
            state.step = "menu"
            state.revision += 1
            enqueue(session, keyring, actor, "Токен получен. Проверяем подключение; результат пришлём здесь.")
        else:
            enqueue(session, keyring, actor, "Сначала выберите программу, затем отправьте токен нового бота.", main_buttons(settings))
        return
    words = value.split(maxsplit=1)
    is_start = bool(words and words[0].split("@", 1)[0].lower() == "/start")
    if is_start or command in {"menu", "required-channel:check"}:
        if is_start:
            ui = ui_data(state)
            if ui.get("message_id"):
                # Keep the old control until Telegram confirms its replacement at the chat bottom.
                ui["replace_anchor"] = ui["message_id"]
                save_ui(state, ui)
        state.step, state.program_id = "menu", None
        enqueue(session, keyring, actor,
                heading("Gramly Partners", "program", "🐊") + "\n\n<blockquote>Подключите своего бота к партнёрской программе. Продажи, доход и управление — в личном кабинете.</blockquote>\n\nВыберите программу, чтобы начать."
                + ("\n\n<b>Тестовый контур</b> · оплаты и выплаты без реальных денег."
                   if settings.payment_environment == "test" else
                   "\n\nСтатистика продаж и заявки на выплату — в личном кабинете.")
                + ("\n\n" + legal_document_links() if settings.legal_documents_enabled else ""), main_buttons(settings),
                banner=None)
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
                    "Каталог, покупки и выдача — в вашем боте. Управление и статистика — в личном кабинете.")
        else:
            state.step, state.program_id = "token", program.id
            section(session, keyring, actor, "Подключение бота",
                    "Создайте нового бота в @BotFather командой /newbot и отправьте его токен сюда."
                    "\n\nСообщение с токеном удалим после получения.\n\n" + program.instructions,
                    {"inline_keyboard": [[button("Отмена", "back", data="menu")]]})
    elif command == "faq":
        rows = list(await session.scalars(select(Faq).order_by(Faq.id)))
        content = "\n\n".join(f"{row.question}\n{row.answer}" for row in rows)
        markup = [[button("Меню", "back", data="menu")]]
        if settings.legal_documents_enabled:
            markup.insert(0, [button("Документы", "faq", data="documents")])
        section(session, keyring, actor, "FAQ · GramlyPartners", content or "Ответы появятся здесь.",
                {"inline_keyboard": markup},
                "Полные ответы также доступны в личном кабинете.",
                icon="faq", fallback="❔")
    elif command == "documents" and settings.legal_documents_enabled:
        enqueue(session, keyring, actor, "<b>Документы</b>\n\n" + legal_document_links(),
                {"inline_keyboard": [[button("Поддержка", "faq", url=SUPPORT_URL)],
                                     [button("Назад", "back", data="faq")]]})
    else:
        enqueue(session, keyring, actor, "Выберите действие ниже.", main_buttons(settings))


async def owner_event(session: AsyncSession, settings: Settings, keyring: TokenKeyring,
                      telegram: Telegram, update: dict[str, Any], membership: dict[str, Any] | None = None) -> None:
    from .owner_ui import cleanup_input, save_ui, ui_data
    session.info["owner_ui_enabled"] = settings.owner_ui_enabled
    try:
        await _owner_event(session, settings, keyring, telegram, update, membership)
        actor = actor_id(update)
        message = update.get("message") or {}
        if actor and message.get("chat", {}).get("type") == "private":
            if not TOKEN_PATTERN.search(str(message.get("text") or message.get("caption") or "")):
                cleanup_input(session, keyring, actor, message.get("message_id"))
        callback = update.get("callback_query") or {}
        state = session.info.get("owner_ui_state")
        old_id = (callback.get("message") or {}).get("message_id")
        if actor and state and ui_data(state).get("revision") and type(old_id) is int and old_id != ui_data(state).get("message_id"):
            ui = ui_data(state)
            ui["retired_ids"] = list(dict.fromkeys([*ui.get("retired_ids", []), old_id]))
            save_ui(state, ui)
    finally:
        session.info.pop("owner_ui_state", None)
        session.info.pop("owner_ui_route", None)
        session.info.pop("owner_ui_request_id", None)


async def bot_operation(session: AsyncSession, settings: Settings, keyring: TokenKeyring,
                        telegram: Telegram, event: InboxEvent, payload: dict[str, Any],
                        probe: dict[str, Any] | None = None) -> None:
    _icons.set(settings.owner_premium_emoji)
    bot = await session.scalar(select(ManagedBot).where(ManagedBot.id == event.bot_id).with_for_update())
    if not bot or payload.get("revision") != bot.revision or not bot.token_ciphertext:
        return
    token = keyring.decrypt(bot.token_ciphertext)
    owner = await session.get(Owner, bot.owner_id)
    assert owner is not None
    expected = f"{settings.public_webhook_base_url.rstrip('/')}/webhooks/clients/{bot.id}"
    try:
        info = probe["webhook"] if probe else await telegram.call(token, "getWebhookInfo")
    except TelegramError as exc:
        if payload.get("kind") != "detach" or exc.code != "token_revoked":
            raise
        # Revoked credentials cannot clear Telegram remotely, but must be removable locally.
        info = {"url": "", "cleanup_unconfirmed": True}
    if payload.get("kind") == "detach":
        if info.get("url") == expected and probe is None:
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
    if probe is None:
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
    message = update.get("message") or (update.get("callback_query") or {}).get("message") or {}
    chat, actor = message.get("chat") or {}, actor_id(update)
    if (type(actor) is not int or not 0 < actor <= 2**63 - 1 or chat.get("type") != "private"
            or type(chat.get("id")) is not int or chat["id"] != actor):
        return
    instance = await session.scalar(select(ProgramAssignment).where(
        ProgramAssignment.bot_id == bot.id, ProgramAssignment.program_id == bot.program_id,
        ProgramAssignment.ended_at.is_(None)))
    if settings.circles_enabled:
        from . import buyer, payments

        callback = (update.get("callback_query") or {}).get("data", "")
        command = str(message.get("text") or "").partition(" ")[0].partition("@")[0]
        if isinstance(callback, str) and callback.startswith("pay:"):
            await payments.process_callback(session, settings, keyring, event, update)
        elif command == "/purchases" or isinstance(callback, str) and callback.startswith(
                ("buyer:purchases", "buyer:deliver:")):
            await buyer.handle(session, settings, keyring, event, update)
        else:
            text = "Магазин переехал. Старые покупки доступны через /purchases."
            if settings.interface_bot_username:
                text += f" Новый бот: @{settings.interface_bot_username.lstrip('@')}."
            payments.enqueue(session, keyring, bot.id, actor, "sendMessage", {"chat_id": actor, "text": text})
        return
    if instance:
        from .buyer_notifications import record_activity
        await record_activity(session, settings, bot, instance, event, update)
    if str(message.get("text", "")).startswith("/start") and "callback_query" not in update:
        started_at = event.created_at
        timestamp = message.get("date")
        if type(timestamp) is int and 0 < timestamp <= utcnow().timestamp() + 30:
            started_at = datetime.fromtimestamp(timestamp, UTC)
        await session.execute(insert(StartEvent).values(
            bot_id=bot.id, telegram_user_id=actor, update_id=f"telegram:{event.update_id}",
            instance_id=instance.id if instance else None,
            occurred_at=started_at, is_test=settings.payment_environment == "test",
        ).on_conflict_do_nothing(index_elements=["bot_id", "update_id"]))
    from . import buyer, payments
    if not await payments.process_callback(session, settings, keyring, event, update):
        await buyer.handle(session, settings, keyring, event, update)
