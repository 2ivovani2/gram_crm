from __future__ import annotations

import asyncio
import html
import io
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import PurePath
from typing import Any, cast
from zoneinfo import ZoneInfo

import redis.asyncio as redis
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.filters.command import CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestChat,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
    TelegramObject,
    Update,
    WebAppInfo,
)
from aiogram.types import (
    InlineKeyboardButton as TelegramInlineKeyboardButton,
)
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .billing import create_crypto_checkout, create_stars_checkout, settle_stars_payment
from .billing_offers import BUSINESS_DISCOUNTS, business_quote, stars_invoice_options
from .bot_diagnostics import diagnostics_text, resolve_incident
from .bot_ui import (
    inline_button,
    load_bot_ui_theme,
)
from .campaigns import record_campaign_touch
from .channel_approval import (
    ApprovalConflict,
    approval_settings,
    channel_approval_enabled,
    channel_request_counts,
    owned_channel,
    set_channel_approval,
)
from .channel_connections import connect_channels, connection_rights, disconnect_channel
from .commercial import (
    BotLimitError,
    access_for_owner,
    ensure_free_access,
    feature_flag_enabled,
    payment_method_ready,
)
from .config import Settings, get_settings
from .content_compiler import AttachmentSpec, compile_step
from .content_service import (
    ContentValidationError,
    DraftConflictError,
    _flow_usage,
    add_draft_step,
    check_draft_revision,
    clone_bot_configuration,
    copy_step,
    delete_step,
    draft_snapshot,
    ensure_default_farewell_flow,
    ensure_default_welcome_flow,
    flow_timeline_seconds,
    move_step,
    open_draft,
    owner_flow_attachment_limit,
    owner_flow_step_limit,
    publish_draft,
    replace_draft_step,
    replace_step_keyboard,
    set_chain_button_style,
    set_first_delay,
    set_flow_assignments,
    set_step_delay,
    set_step_link_preview,
    validate_step_keyboard,
)
from .crypto import TokenDecryptionError, TokenKeyring
from .crypto_pay import CryptoPayClient, CryptoPayError
from .db import independent_session, session_factory
from .delays import DelayParseError, format_delay_clock, parse_delay
from .finance import (
    FinanceError,
    available_balance,
    ensure_referral_code,
    record_first_touch,
)
from .flow_delivery import compile_preview_operations
from .join_request_policy import JOIN_REQUEST_MAX_TIMELINE_SECONDS
from .learning import schedule_learning_notifications
from .message_catalog import install_template
from .models import (
    Channel,
    ChannelApprovalBatch,
    ContentAttachment,
    ContentFlow,
    ContentFlowVersion,
    FlowChannelAssignment,
    ManagedBot,
    MessageTemplate,
    Owner,
    OwnerServiceActivity,
    Payment,
    Plan,
    PrivateSubscription,
)
from .owner_repository import (
    bot_channels,
    bot_contact_statistics,
    bot_statistics,
    create_managed_bot,
    delete_bot,
    list_owned_bots,
    owned_bot,
    owner_from_telegram,
    set_audience_captcha,
    set_webhook_configured,
    update_delay,
)
from .owner_ui import (
    START_INTRO_URL,
    OwnerUiMiddleware,
    answer_with_reply_keyboard,
    legal_command,
    show_owner_ui_page,
    track_preview,
)
from .owner_ui import render_owner_ui as answer_with_ui_fallback
from .owner_ui import render_owner_ui as edit_with_ui_fallback
from .private_subscriptions import private_manager, private_payload, set_private_renewal
from .required_channel import check_required_membership, record_required_membership_update
from .rotation import (
    owner_rotation_channels,
    rotation_statistics,
    set_priority_channel,
)
from .storage import MediaTooLargeError, ObjectStorage, ObjectStorageError
from .telegram_delivery import send_compiled_operation
from .transfer_preflight import competing_admins

logger = logging.getLogger(__name__)
router = Router(name="gramly-welcome-owner")
BOTS_PER_PAGE = 6
SUPPORTED_CONTENT = {
    "text",
    "animation",
    "audio",
    "contact",
    "dice",
    "document",
    "location",
    "photo",
    "poll",
    "sticker",
    "venue",
    "video",
    "video_note",
    "voice",
}
DOWNLOADABLE_TYPES = {
    "animation",
    "audio",
    "document",
    "photo",
    "sticker",
    "video",
    "video_note",
    "voice",
}


def owner_button(
    *,
    text: str,
    callback_data: str | None = None,
    url: str | None = None,
    web_app: WebAppInfo | None = None,
    style: str | None = None,
    emoji_key: str | None = None,
    theme: Any = None,
) -> TelegramInlineKeyboardButton:
    """Build every owner-bot button through the shared Premium Emoji theme."""

    return inline_button(
        text,
        callback_data=callback_data,
        url=url,
        web_app=web_app,
        style=style,
        emoji_key=emoji_key,
        theme=theme,
    )


async def owner_answer(
    message: Message,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    operation_key: str | None = None,
) -> None:
    """Send owner UI copy with one semantic Premium Emoji and safe fallback."""

    await answer_with_ui_fallback(message, text, reply_markup=reply_markup, operation_key=operation_key)


def catalog_button(bot_id: int = 0, theme: Any = None) -> TelegramInlineKeyboardButton:
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(get_settings().mini_app_url)
    query = dict(parse_qsl(parts.query))
    query["section"] = "catalog"
    if bot_id:
        query["bot_id"] = str(bot_id)
    else:
        query.pop("bot_id", None)
    url = urlunsplit(parts._replace(query=urlencode(query)))
    return owner_button(text="Шаблоны в Mini App", web_app=WebAppInfo(url=url), emoji_key="copy", theme=theme)


def _callback_message(callback: CallbackQuery) -> Message:
    return cast(Message, callback.message)


def _owner_display_name(owner: Owner) -> str:
    """Return a safe, human name for personalised owner-bot copy."""

    return html.escape(owner.first_name.strip() or "друг")


class AddBotState(StatesGroup):
    waiting_for_token = State()
    waiting_for_template = State()


class ReconnectBotState(StatesGroup):
    waiting_for_token = State()


class WelcomeMessageState(StatesGroup):
    waiting_for_message = State()
    waiting_for_confirmation = State()


class WelcomeButtonState(StatesGroup):
    waiting_for_buttons = State()
    choosing_colors = State()


class ChainDelayState(StatesGroup):
    waiting_for_delay = State()


class ChannelConnectionState(StatesGroup):
    selecting = State()


class ChannelApprovalDelayState(StatesGroup):
    waiting_for_delay = State()


class BotDelayState(StatesGroup):
    waiting_for_delay = State()


class OwnerMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if data.get("owner_public_document"):
            return await handler(event, data)
        user = getattr(event, "from_user", None)
        if user is None:
            return None
        state = cast(FSMContext, data["state"])
        if (isinstance(event, CallbackQuery) and
                await state.get_state() == ChannelConnectionState.selecting.state and
                not (event.data or "").startswith(("connect:", "connect-check:", "connect-more:", "connect-confirm:"))):
            await state.clear()
        if data.get("owner_ui_leave_form"):
            state = cast(FSMContext, data["state"])
            staged = await state.get_data()
            if staged.get("composer_items") or staged.get("composer_attachments"):
                try:
                    await _delete_staged_media(staged)
                except Exception:
                    logger.warning("Could not clean abandoned composer media")
            await state.clear()
            data["raw_state"] = None
        async with session_factory() as session:
            owner = await owner_from_telegram(session, user)
            data["owner"] = owner
            if isinstance(event, Message):
                command = (event.text or "").split(maxsplit=1)
                if len(command) == 2 and command[0].split("@", 1)[0] == "/start" and command[1].startswith("ref_"):
                    await record_first_touch(session, owner.id, command[1][4:])
                elif len(command) == 2 and command[0].split("@", 1)[0] == "/start" and command[1].startswith("cmp_"):
                    await record_campaign_touch(session, owner.id, command[1][4:])
            is_check = isinstance(event, CallbackQuery) and event.data == "required-channel:check"
            if not is_check and not (isinstance(event, Message) and event.successful_payment):
                membership = await check_required_membership(session, cast(Bot, data["bot"]), owner)
                if not membership.allowed:
                    text = (
                        "📣 <b>Подпишитесь на новости Gramly</b>\n\n"
                        f"Чтобы пользоваться GramlyHello, вступите в канал "
                        f"<b>{html.escape(membership.config.title)}</b>, затем нажмите «Проверить подписку»."
                    )
                    markup = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [owner_button(text="📣 Подписаться", url=membership.config.url)],
                            [
                                owner_button(
                                    text="🔄 Проверить подписку",
                                    callback_data="required-channel:check",
                                )
                            ],
                        ]
                    )
                    if isinstance(event, CallbackQuery):
                        await edit_with_ui_fallback(_callback_message(event), text, reply_markup=markup)
                        await event.answer(
                            "Telegram временно недоступен." if membership.temporarily_unavailable else "Подписка не найдена",
                            show_alert=membership.temporarily_unavailable,
                        )
                    elif isinstance(event, Message):
                        await owner_answer(event, text, reply_markup=markup)
                    elif isinstance(event, PreCheckoutQuery):
                        await event.answer(ok=False, error_message="Сначала подпишитесь на новости Gramly.")
                    return None
        result = await handler(event, data)
        if isinstance(event, (Message, CallbackQuery)):
            try:
                async with session_factory() as session:
                    await schedule_learning_notifications(session, data["owner"].id)
            except Exception:
                logger.exception(
                    "Learning notification scheduling failed owner_id=%s",
                    data["owner"].id,
                )
        return result


async def main_keyboard(*, show_view_offer: bool = False) -> InlineKeyboardMarkup:
    async with session_factory() as session:
        theme = await load_bot_ui_theme(session)
    settings = get_settings()
    rows = [
            [
                inline_button(
                    "Открыть Gramly",
                    web_app=WebAppInfo(url=settings.mini_app_url),
                    style="primary",
                    emoji_key="important",
                    theme=theme,
                )
            ],
            [
                inline_button(
                    "Мои боты",
                    callback_data="menu:bots",
                    emoji_key="bot",
                    theme=theme,
                ),
                inline_button(
                    "Видеообучение",
                    web_app=WebAppInfo(url=f"{settings.mini_app_url}?section=learning"),
                    emoji_key="guide",
                    theme=theme,
                ),
            ],
            [
                inline_button(
                    "Подписка",
                    callback_data="menu:subscription",
                    emoji_key="subscription",
                    theme=theme,
                ),
                inline_button(
                    "Поддержка и Обратная связь",
                    callback_data="menu:support",
                    emoji_key="help",
                    theme=theme,
                ),
            ],
            [
                inline_button(
                    "Сайт Gramly",
                    url="https://gramly.tech",
                    emoji_key="next",
                    theme=theme,
                )
            ],
        ]
    if settings.content_setup_enabled:
        rows.insert(-1, [inline_button("Настройка приветок", callback_data="setup:out:0", theme=theme)])
    rows.insert(-1, [inline_button("Баланс · USDT", callback_data="menu:wallet", theme=theme)])
    if settings.view_bot_username:
        rows.insert(-1, [inline_button(
            "GramlyView · аналитика каналов",
            url=f"https://t.me/{settings.view_bot_username.lstrip('@')}?start=from_hello",
            emoji_key="analytics", theme=theme,
        )])
        if show_view_offer:
            rows.insert(-1, [inline_button(
                "Скрыть предложение View", callback_data="menu:hide-view-offer",
                emoji_key="delete", theme=theme,
            )])
    rows.extend(_legal_rows())
    return InlineKeyboardMarkup(inline_keyboard=rows)


LEGAL_DOCUMENTS = {"privacy": "Политика конфиденциальности", "terms": "Пользовательское соглашение"}


def _legal_rows() -> list[list[TelegramInlineKeyboardButton]]:
    return [[owner_button(text=title, url=f"https://gramly.tech/{command}/")]
            for command, title in LEGAL_DOCUMENTS.items()]


def _one_button(text: str, callback: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[owner_button(text=text, callback_data=callback)]])


def _home_row() -> list[TelegramInlineKeyboardButton]:
    return [
        owner_button(
            text="🏠 Главное меню",
            callback_data="menu:home",
            emoji_key="home",
        )
    ]


def _add_to_channel_url(bot: ManagedBot) -> str:
    return f"https://t.me/{bot.username}?startchannel&admin=invite_users+manage_chat"


def _connection_keyboard(bot: ManagedBot) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                owner_button(
                    text=f"➕ Добавить @{bot.username} в канал",
                    url=_add_to_channel_url(bot),
                )
            ],
            [
                owner_button(
                    text="🔄 Проверить подключение",
                    callback_data=f"connect-check:{bot.id}",
                )
            ],
            [owner_button(text="⚙️ Открыть карточку бота", callback_data=f"bot:{bot.id}")],
            [owner_button(text="⬅️ К списку ботов", callback_data="menu:bots")],
            _home_row(),
        ]
    )


def _format_delay(seconds: int) -> str:
    if not seconds:
        return "сразу"
    parts = []
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if days:
        parts.append(f"{days} д")
    if hours:
        parts.append(f"{hours} ч")
    if minutes:
        parts.append(f"{minutes} мин")
    if seconds:
        parts.append(f"{seconds} сек")
    return " ".join(parts)


def _delay_prompt(label: str, current: int) -> str:
    return (
        f"⏱ <b>{label}</b>\n\n"
        "Отправьте задержку в формате <code>ДД:ЧЧ:ММ:СС</code>. "
        "Сокращённые варианты выравниваются справа: <code>05:30</code> — 5 минут 30 секунд.\n\n"
        "Можно использовать переполнение: <code>00:25:00:00</code> станет 1 днём и 1 часом. "
        "Допустимо от <code>0</code> до <code>180:00:00:00</code>.\n\n"
        f"Сейчас: <code>{format_delay_clock(current)}</code>."
    )


def _entity_dump(entities: list[Any] | None) -> list[dict[str, Any]]:
    return [entity.model_dump(mode="json", exclude_none=True) for entity in (entities or [])]


def _import_url_keyboard(message: Message) -> dict[str, Any] | None:
    """Only import portable URL actions; another bot's callbacks are not ours."""
    markup = message.reply_markup
    if markup is None:
        return None
    rows = [[{"text": button.text, "action_type": "url", "value": button.url,
              "style": button.style or "default"} for button in row if button.url]
            for row in markup.inline_keyboard]
    rows = [row for row in rows if row]
    if not rows:
        return None
    return validate_step_keyboard({
        "kind": "inline",
        "rows": rows,
    })


def serialize_message(message: Message) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": message.content_type,
        "text": message.text,
        "caption": message.caption,
        "entities": _entity_dump(message.entities),
        "caption_entities": _entity_dump(message.caption_entities),
        "has_spoiler": bool(message.has_media_spoiler),
    }
    for field in ("location", "contact", "venue", "dice", "poll"):
        value = getattr(message, field, None)
        if value is not None:
            payload[field] = value.model_dump(mode="json", exclude_none=True)
    return {key: value for key, value in payload.items() if value not in (None, [], {})}


def _downloadable(message: Message) -> tuple[str, Any, str, str] | None:
    kind = message.content_type
    if kind == "photo" and message.photo:
        return kind, message.photo[-1], "photo.jpg", "image/jpeg"
    obj = getattr(message, kind, None) if kind in DOWNLOADABLE_TYPES else None
    if obj is None:
        return None
    fallback = {
        "animation": ("animation.mp4", "video/mp4"),
        "audio": ("audio.mp3", "audio/mpeg"),
        "document": ("document.bin", "application/octet-stream"),
        "sticker": (
            "sticker.tgs"
            if getattr(obj, "is_animated", False)
            else "sticker.webm"
            if getattr(obj, "is_video", False)
            else "sticker.webp",
            "application/x-tgsticker"
            if getattr(obj, "is_animated", False)
            else "video/webm"
            if getattr(obj, "is_video", False)
            else "image/webp",
        ),
        "video": ("video.mp4", "video/mp4"),
        "video_note": ("video-note.mp4", "video/mp4"),
        "voice": ("voice.ogg", "audio/ogg"),
    }[kind]
    name = PurePath(getattr(obj, "file_name", "") or fallback[0]).name
    mime = getattr(obj, "mime_type", "") or fallback[1]
    return kind, obj, name, mime


def _native_sticker_metadata(message: Message) -> dict[str, Any] | None:
    sticker = message.sticker
    if sticker is None:
        return None
    return {
        "type": str(sticker.type),
        "custom_emoji_id": sticker.custom_emoji_id,
        "set_name": sticker.set_name,
        "file_unique_id": sticker.file_unique_id,
        "emoji": sticker.emoji,
        "format": "animated" if sticker.is_animated else "video" if sticker.is_video else "static",
        "premium_animation": getattr(sticker, "premium_animation", None) is not None,
    }


async def _unreferenced_media(keys: list[str]) -> list[str]:
    from .media_cleanup import unreferenced_keys

    return await unreferenced_keys(keys)


async def download_message_media(
    bot: Bot, message: Message, storage: ObjectStorage, prefix: str, *, owner_id: int | None = None
) -> dict[str, Any] | None:
    item = _downloadable(message)
    if item is None:
        return None
    kind, telegram_file, filename, mime = item
    declared = int(getattr(telegram_file, "file_size", 0) or 0)
    if declared > storage.max_bytes:
        raise MediaTooLargeError("Файл превышает лимит Telegram-бота 20 МБ.")
    from fastapi import HTTPException

    from .media_quota import finish_upload, release_upload, reserve_upload, stage_upload, upload_slots

    try:
        media_id = await reserve_upload(owner_id, declared or storage.max_bytes) if owner_id is not None else None
    except HTTPException as exc:
        raise ContentValidationError(str(exc.detail)) from exc
    try:
        async with upload_slots, asyncio.timeout(120):
            target = io.BytesIO()
            await bot.download(telegram_file, destination=target)
            body = target.getvalue()
            key = f"{prefix}/{uuid.uuid4().hex}-{filename}"
            if len(body) > storage.max_bytes:
                raise MediaTooLargeError("Файл превышает лимит Telegram-бота 20 МБ.")
            if media_id is not None:
                await stage_upload(media_id, {"media_type": kind, "storage_key": key,
                    "original_name": filename, "mime_type": mime, "size": len(body), "payload": {}})
            await storage.upload(key, body, mime)
    except BaseException:
        if media_id is not None:
            await release_upload(media_id)
        raise
    result: dict[str, Any] = {
        "media_type": kind,
        "storage_key": key,
        "original_name": filename,
        "mime_type": mime,
        "size": len(body),
    }
    if kind == "sticker" and message.sticker is not None:
        result["payload"] = {"telegram_native": _native_sticker_metadata(message)}
    if media_id is not None:
        await finish_upload(media_id, result)
    return result


async def configure_customer_webhook(managed: ManagedBot, token: str, settings: Settings) -> None:
    url = f"{settings.public_webhook_base_url.rstrip('/')}/{managed.public_id}/{managed.path_secret}/"
    async with Bot(token=token) as bot:
        await bot.set_webhook(
            url,
            ip_address=settings.webhook_ip_address or None,
            secret_token=managed.webhook_secret,
            allowed_updates=["message", "callback_query", "my_chat_member", "chat_member", "chat_join_request"],
            drop_pending_updates=False,
            max_connections=20,
        )


async def remove_customer_webhook(managed: ManagedBot, settings: Settings) -> None:
    token = TokenKeyring.parse(settings.token_encryption_keys).decrypt(managed.token_ciphertext)
    async with Bot(token=token) as bot:
        await bot.delete_webhook(drop_pending_updates=True)


@router.message(CommandStart())
async def start(message: Message, owner: Owner, state: FSMContext) -> None:
    command = (message.text or "").split(maxsplit=1)
    if len(command) == 2 and command[1] == "add_bot":
        await start_bot_connection(message, state)
        return
    await state.clear()
    if len(command) == 2 and command[1] == "setup_create":
        from .setup_bot import show_bot_picker
        await show_bot_picker(message, owner, [])
        return
    if len(command) == 2 and command[1].startswith("setup_"):
        from .setup_bot import accept_invite
        await accept_invite(message, owner, command[1][6:])
        return
    if len(command) == 2 and command[1].startswith("connect_"):
        raw_id = command[1][8:]
        if raw_id.isdigit():
            await start_channel_selection(message, owner, state, int(raw_id))
            return
    if len(command) == 2 and command[1] == "private":
        await send_crypto_checkout(message, owner, months=1, offer="private_weekly")
        return
    if len(command) == 2 and command[1] == "from_view":
        async with session_factory() as session:
            activity = await session.scalar(select(OwnerServiceActivity).where(
                OwnerServiceActivity.owner_id == owner.id,
                OwnerServiceActivity.service == "hello",
            ))
            if activity:
                activity.last_event = "start_from_view"
                await session.commit()
    if len(command) == 2 and command[1].startswith("catalog_"):
        raw_id = command[1][8:]
        if raw_id.isdigit():
            async with session_factory() as session:
                template = await session.get(MessageTemplate, int(raw_id))
            if template is not None and template.is_active:
                await state.set_state(AddBotState.waiting_for_token)
                await state.update_data(catalog_template_id=template.id)
                await owner_answer(message, f"<b>Новый бот из шаблона «{html.escape(template.title)}»</b>\n\n"
                    "Создайте нового бота в @BotFather и отправьте его токен. После подключения добавим независимый черновик. "
                    "Каналы и действующие цепочки не меняются.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[owner_button(text="Отмена", callback_data="cancel")], _home_row()]))
                return
    if len(command) == 2 and command[1].startswith("ref_"):
        async with session_factory() as session:
            await record_first_touch(session, owner.id, command[1][4:])
    await show_main_menu(message, owner, start_intro=len(command) == 1 and message.chat.type == "private")


@router.message(legal_command)
async def legal_document(message: Message, command: CommandObject) -> None:
    title = LEGAL_DOCUMENTS[command.command]
    await message.answer(
        f"{title} Gramly Hello",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [owner_button(text=title, url=f"https://gramly.tech/{command.command}/")],
        ]),
    )


@router.message(Command("help"))
async def help_command(message: Message, owner: Owner) -> None:
    settings = get_settings()
    await owner_answer(
        message,
        "<b>Видеообучение и поддержка</b>\n\nКороткие уроки показывают реальные действия внутри Gramly. Если вопрос останется, напишите команде поддержки.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [owner_button(text="Видеообучение", web_app=WebAppInfo(url=f"{settings.mini_app_url}?section=learning"), emoji_key="guide", style="primary")],
                [owner_button(text="Написать в поддержку", url="https://t.me/gramlymanager", emoji_key="help")],
                *_legal_rows(),
                _home_row(),
            ]
        ),
    )


@router.callback_query(F.data.startswith("guide:"))
async def guide(callback: CallbackQuery, owner: Owner) -> None:
    settings = get_settings()
    await owner_answer(
        _callback_message(callback),
        "<b>Старый гайд заменён видеообучением</b>\n\n"
        "Откройте новую библиотеку из 14 коротких уроков по всем основным сценариям Gramly.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    owner_button(
                        text="Видеообучение",
                        web_app=WebAppInfo(url=f"{settings.mini_app_url}?section=learning"),
                        emoji_key="guide",
                        style="primary",
                    )
                ],
                _home_row(),
            ]
        ),
    )
    await callback.answer()


async def show_main_menu(message: Message, owner: Owner, *, start_intro: bool = False) -> None:
    show_view_offer = False
    if get_settings().view_bot_username:
        now = datetime.now(UTC)
        async with session_factory() as session:
            hello = await session.scalar(select(OwnerServiceActivity).where(
                OwnerServiceActivity.owner_id == owner.id,
                OwnerServiceActivity.service == "hello",
            ).with_for_update())
            view_used = await session.scalar(select(OwnerServiceActivity.id).where(
                OwnerServiceActivity.owner_id == owner.id,
                OwnerServiceActivity.service == "view",
            ))
            if hello and view_used is None and not hello.cross_offer_hidden and (
                hello.cross_offer_at is None or hello.cross_offer_at <= now - timedelta(days=30)
            ):
                show_view_offer = True
                hello.cross_offer_at = now
                await session.commit()
    markup = await main_keyboard(show_view_offer=show_view_offer)
    if start_intro:
        markup.inline_keyboard.insert(1, [owner_button(text="Смотреть видео", url=START_INTRO_URL)])
    offer = "\n\n<b>Новый сервис · GramlyView</b>\nБесплатная аналитика каналов. Ссылка есть в меню." if show_view_offer else ""
    await answer_with_ui_fallback(
        message,
        "<b>Gramly Hello</b>" if start_intro else
        f"🏠 <b>{_owner_display_name(owner)}, добро пожаловать в Gramly</b>\n\n"
        "Приветка — личное сообщение от вашего бота для нового подписчика Telegram. "
        "Подключите бота и канал, напишите сообщение и запустите сценарий.\n\n"
        f"Выберите следующий шаг:{offer}",
        reply_markup=markup,
        video_menu=start_intro,
    )


@router.callback_query(F.data == "menu:support")
async def support_menu(callback: CallbackQuery) -> None:
    await owner_answer(_callback_message(callback),
        "<b>Поддержка GramlyHello</b>\n\nЗдесь можно сообщить об ошибке, предложить улучшение или задать вопрос менеджеру. "
        "Так мы быстрее разберёмся:\n<b>Что нажал → что ожидал увидеть → что фактически произошло.</b>\n\n"
        "Приложите скриншот или короткое видео, укажите username бота и примерное время ошибки. "
        "Не отправляйте токены, пароли и коды входа.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [owner_button(text="Написать в поддержку", url="https://t.me/gramlymanager", emoji_key="help")],
            *_legal_rows(),
            _home_row(),
        ]))
    await callback.answer()


@router.callback_query(F.data.startswith("catalog:"))
@router.callback_query(F.data.startswith("catalog-filter:"))
@router.callback_query(F.data.startswith("catalog-view:"))
@router.callback_query(F.data.startswith("catalog-add:"))
async def catalog_menu(callback: CallbackQuery, owner: Owner) -> None:
    """Old catalog buttons only redirect; never install from a stale callback."""
    parts = (callback.data or "").split(":")
    if len(parts) < 2 or not parts[1].isdigit():
        await callback.answer("Некорректный экран", show_alert=True)
        return
    bot_id = int(parts[1])
    if bot_id and await _get_owned(owner, str(bot_id)) is None:
        await callback.answer("Бот недоступен", show_alert=True)
        return
    await owner_answer(_callback_message(callback),
        "<b>Шаблоны сообщений — в Mini App</b>\n\n"
        "Откройте каталог: там можно посмотреть шаблон и добавить независимую цепочку. "
        "Затем её можно редактировать здесь или в Mini App. Действующие цепочки не изменятся.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [catalog_button(bot_id)], _home_row(),
        ]))
    await callback.answer()


@router.callback_query(F.data == "menu:bots")
async def bots_menu_callback(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    await state.clear()
    await show_bots(_callback_message(callback), owner, 0)
    await callback.answer()


@router.message(F.text == "🤖 Мои Боты")
async def bots_menu(message: Message, owner: Owner, state: FSMContext) -> None:
    await state.clear()
    await show_bots(message, owner, 0)


async def show_bots(target: Message, owner: Owner, page: int) -> None:
    async with session_factory() as session:
        bots, total = await list_owned_bots(session, owner.id, page * BOTS_PER_PAGE, BOTS_PER_PAGE)
    page_count = max(1, (total + BOTS_PER_PAGE - 1) // BOTS_PER_PAGE)
    page = max(0, min(page, page_count - 1))
    rows: list[list[TelegramInlineKeyboardButton]] = []
    for item in bots:
        rows.append(
            [
                owner_button(
                    text=f"@{item.username or item.display_name}",
                    callback_data=f"bot:{item.id}",
                    emoji_key="bot",
                )
            ]
        )
    navigation: list[TelegramInlineKeyboardButton] = []
    if page:
        navigation.append(owner_button(text="⬅️ Назад", callback_data=f"bots:{page - 1}"))
    if page + 1 < page_count:
        navigation.append(owner_button(text="Вперёд ➡️", callback_data=f"bots:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([owner_button(text="Создать бота", callback_data="bot:add", emoji_key="add")])
    rows.append(_home_row())
    text = (
        f"🤖 <b>{_owner_display_name(owner)}, подключим первого бота?</b>\n\n"
        "После подключения вы сможете добавить каналы, собрать персональную цепочку "
        "приветствий и включить автоматическую обработку заявок. Начните с кнопки ниже — "
        "весь процесс займёт несколько минут."
        if not total
        else f"🤖 <b>{_owner_display_name(owner)}, ваши боты · {total}</b>\n\n"
        "Выберите нужного бота, чтобы изменить его каналы, приветствия, автоматизацию "
        "или посмотреть актуальную статистику:"
    )
    await answer_with_ui_fallback(
        target,
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("bots:"))
async def paginate_bots(callback: CallbackQuery, owner: Owner) -> None:
    message = _callback_message(callback)
    await show_bots(message, owner, int((callback.data or "").split(":")[1]))
    await callback.answer()


async def start_bot_connection(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(AddBotState.waiting_for_token)
    await owner_answer(
        message,
        "🤖 <b>Подключение бота · шаг 1 из 3</b>\n\n"
        "Создайте бота в @BotFather командой <code>/newbot</code>, скопируйте токен "
        "и отправьте его сюда.\n\n🔒 Сообщение с токеном удалится сразу после получения.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [owner_button(text="🤖 Открыть @BotFather", url="https://t.me/BotFather?start=bot")],
                [owner_button(text="❌ Отмена", callback_data="cancel")],
                _home_row(),
            ]
        ),
    )


@router.callback_query(F.data == "bot:add")
async def add_bot(callback: CallbackQuery, state: FSMContext) -> None:
    await start_bot_connection(_callback_message(callback), state)
    await callback.answer()


@router.message(AddBotState.waiting_for_token, ~F.successful_payment)
async def receive_token(message: Message, owner: Owner, state: FSMContext) -> None:
    token = (message.text or "").strip()
    try:
        await message.delete()
    except TelegramAPIError:
        pass
    if not token or ":" not in token or len(token) > 200:
        await owner_answer(
            message,
            "⚠️ Токен выглядит некорректно. Проверьте его и отправьте ещё раз.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [owner_button(text="❌ Отменить подключение", callback_data="cancel")],
                    _home_row(),
                ]
            ),
        )
        return
    managed: ManagedBot | None = None
    template_bots: list[ManagedBot] = []
    settings = get_settings()
    try:
        async with Bot(token=token) as probe:
            info = await probe.get_me()
        async with session_factory() as session:
            managed = await create_managed_bot(session, owner.id, token, info, settings)
        await configure_customer_webhook(managed, token, settings)
        async with session_factory() as session:
            await set_webhook_configured(session, managed.id, True)
            await ensure_free_access(session, owner.id)
            owned, _ = await list_owned_bots(session, owner.id, 0, 100)
            template_bots = [item for item in owned if item.id != managed.id]
    except BotLimitError:
        await owner_answer(
            message,
            "⚠️ Достигнут лимит подключённых ботов вашего тарифа.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[_home_row()]),
        )
        return
    except IntegrityError:
        await owner_answer(
            message,
            "⚠️ Этот бот уже подключён к системе другим владельцем.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[_home_row()]),
        )
        return
    except TelegramAPIError:
        if managed:
            async with session_factory() as session:
                await delete_bot(session, managed.id)
        await owner_answer(
            message,
            "⚠️ Не удалось проверить токен или настроить webhook. Проверьте токен и попробуйте ещё раз.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [owner_button(text="❌ Отменить подключение", callback_data="cancel")],
                    _home_row(),
                ]
            ),
        )
        return
    except Exception:
        logger.exception("Could not register customer bot")
        if managed:
            try:
                await remove_customer_webhook(managed, settings)
            except Exception:
                logger.warning(
                    "Could not roll back customer webhook bot_id=%s",
                    managed.id,
                    exc_info=True,
                )
            async with session_factory() as session:
                await delete_bot(session, managed.id)
        await owner_answer(
            message,
            "⚠️ Telegram временно недоступен. Попробуйте чуть позже.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[_home_row()]),
        )
        return
    if (await state.get_data()).get("setup_after_connect"):
        await state.clear()
        await state.update_data(setup_bots=[managed.id])
        from .setup_bot import show_bot_picker
        await show_bot_picker(message, owner, [managed.id])
        return
    catalog_id = (await state.get_data()).get("catalog_template_id")
    if catalog_id:
        try:
            async with session_factory() as session:
                result = await install_template(session, owner_id=owner.id, bot_id=managed.id,
                    template_id=int(catalog_id), key=f"catalog-new:{managed.id}:{catalog_id}")
        except ValueError as exc:
            await state.clear()
            await owner_answer(message, f"Бот подключён, но шаблон не добавлен: {html.escape(str(exc))}. "
                "Откройте каталог и выберите другой шаблон.", reply_markup=_connection_keyboard(managed))
            return
        await state.clear()
        await send_chain_editor(message, owner, int(result["version_id"]))
        return
    if template_bots:
        await state.set_state(AddBotState.waiting_for_template)
        await state.update_data(destination_bot_id=managed.id)
        rows = [
            [
                owner_button(
                    text=f"Скопировать @{item.username or item.display_name}"[:64],
                    callback_data=f"bot-template:{managed.id}:{item.id}",
                    emoji_key="copy",
                )
            ]
            for item in template_bots
        ]
        rows.extend(
            [
                [
                    owner_button(
                        text="Настроить с нуля",
                        callback_data=f"bot-template:{managed.id}:scratch",
                        emoji_key="add",
                    )
                ],
                [catalog_button(managed.id)],
                [owner_button(text="❌ Отмена", callback_data="cancel")],
                _home_row(),
            ]
        )
        await owner_answer(
            message,
            f"✅ <b>Токен принят · шаг 2 из 3</b>\n\n"
            f"Бот <b>@{managed.username}</b> зарегистрирован. Выберите, как его настроить:\n\n"
            "• <b>Скопировать</b> — перенесём цепочки, кнопки, задержки и автоматизацию;\n"
            "• <b>С нуля</b> — создадим чистую конфигурацию.\n\n"
            "Каналы, участники, статистика, доставки и платежи никогда не копируются.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        return
    await state.clear()
    await owner_answer(
        message,
        f"✅ <b>Токен принят · шаг 2 из 3</b>\n\n"
        f"Бот <b>@{managed.username}</b> зарегистрирован. Добавьте его администратором "
        "канала с правом «Добавление подписчиков».",
        reply_markup=_connection_keyboard(managed),
    )


@router.callback_query(F.data.startswith("bot-template:"))
async def apply_bot_template(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    message = _callback_message(callback)
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await callback.answer("Некорректная команда.", show_alert=True)
        return
    try:
        destination_id = int(parts[1])
    except ValueError:
        await callback.answer("Некорректный бот.", show_alert=True)
        return
    data = await state.get_data()
    if data.get("destination_bot_id") != destination_id:
        await callback.answer("Этот экран устарел. Начните подключение заново.", show_alert=True)
        return
    destination = await _get_owned(owner, str(destination_id))
    if destination is None:
        await callback.answer("Новый бот не найден.", show_alert=True)
        return
    if parts[2] == "scratch":
        await state.clear()
        await owner_answer(
            message,
            f"✅ <b>@{destination.username} готов к настройке</b>\n\n"
            "Добавьте бота администратором канала с правом «Добавление подписчиков».",
            reply_markup=_connection_keyboard(destination),
        )
        await callback.answer("Создана чистая конфигурация")
        return
    try:
        source_id = int(parts[2])
        async with session_factory() as session:
            access = await access_for_owner(session, owner.id)
            result = await clone_bot_configuration(
                session,
                owner.id,
                source_id,
                destination.id,
                business_enabled=access.plan_slug == "business",
            )
            source = await owned_bot(session, owner.id, source_id)
    except (ValueError, ContentValidationError) as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    except Exception:
        logger.exception(
            "Could not apply bot template owner_id=%s destination_bot_id=%s",
            owner.id,
            destination.id,
        )
        await callback.answer("Не удалось скопировать настройки. Попробуйте ещё раз.", show_alert=True)
        return
    await state.clear()
    source_name = source.username if source is not None else "шаблона"
    await owner_answer(
        message,
        f"✅ <b>Настройки скопированы из @{html.escape(source_name)}</b>\n\n"
        f"Перенесено цепочек: <b>{result.flows}</b>, версий: <b>{result.versions}</b>, "
        f"шагов: <b>{result.steps}</b>.\n\n"
        "Каналы и рабочая история остались раздельными. Теперь добавьте нового бота "
        "администратором нужного канала.",
        reply_markup=_connection_keyboard(destination),
    )
    await callback.answer("Шаблон применён")


async def _get_owned(owner: Owner, raw_id: str) -> ManagedBot | None:
    try:
        bot_id = int(raw_id)
    except ValueError:
        return None
    async with session_factory() as session:
        return await owned_bot(session, owner.id, bot_id)


async def _channel_picker_icon() -> str:
    async with session_factory() as session:
        theme = await load_bot_ui_theme(session)
    return theme.premium_emoji["channel"]


async def start_channel_selection(message: Message, owner: Owner, state: FSMContext, bot_id: int,
                                  *, keep_selection: bool = False) -> None:
    bot = await _get_owned(owner, str(bot_id))
    if bot is None:
        await owner_answer(message, "Нет доступа к боту.")
        return
    data = await state.get_data() if keep_selection else {}
    nonce = str(data.get("connection_nonce") or uuid.uuid4().hex[:12])
    request_id = uuid.uuid4().int % (2 ** 31)
    await state.set_state(ChannelConnectionState.selecting)
    await state.set_data({"connection_bot_id": bot.id, "connection_nonce": nonce,
                          "connection_request_id": request_id,
                          "connection_chats": data.get("connection_chats", []),
                          "connection_expires_at": (datetime.now(UTC) + timedelta(minutes=15)).isoformat()})
    await answer_with_reply_keyboard(message,
        f"Выберите канал для @{html.escape(bot.username)}.\n"
        "Бот должен быть администратором с правом добавления подписчиков. "
        "После выбора покажем список для подтверждения.",
        ReplyKeyboardMarkup(keyboard=[[KeyboardButton(
            text="Выбрать канал", icon_custom_emoji_id=(await _channel_picker_icon()), request_chat=KeyboardButtonRequestChat(
                request_id=request_id, chat_is_channel=True, request_title=True, request_username=True,
            ),
        )]], resize_keyboard=True, one_time_keyboard=True),
    )


@router.callback_query(F.data.startswith("connect:"))
@router.callback_query(F.data.startswith("connect-check:"))
async def connection_help(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    await start_channel_selection(_callback_message(callback), owner, state,
                                  int((callback.data or "").split(":")[1]))
    await callback.answer()


@router.callback_query(F.data.startswith("connect-more:"))
async def connection_more(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    data = await state.get_data()
    if (await state.get_state() != ChannelConnectionState.selecting.state or
            (callback.data or "").split(":")[1] != data.get("connection_nonce")):
        await callback.answer("Этот выбор уже закрыт.", show_alert=True)
        return
    await start_channel_selection(_callback_message(callback), owner, state,
                                  int(data["connection_bot_id"]), keep_selection=True)
    await callback.answer()


@router.message(ChannelConnectionState.selecting, F.chat_shared)
async def connection_selected(message: Message, owner: Owner, state: FSMContext) -> None:
    data = await state.get_data()
    shared = message.chat_shared
    if shared is None or shared.request_id != data.get("connection_request_id"):
        return
    if datetime.fromisoformat(data["connection_expires_at"]) < datetime.now(UTC):
        await state.clear()
        await owner_answer(message, "Выбор истёк. Откройте «Подключить канал» заново.")
        return
    bot = await _get_owned(owner, str(data["connection_bot_id"]))
    if bot is None:
        await state.clear()
        return
    chats = list(data["connection_chats"])
    if not any(chat["id"] == shared.chat_id for chat in chats):
        if len(chats) >= 10:
            await owner_answer(message, "За один раз можно подключить до 10 каналов.")
            return
        chats.append({"id": shared.chat_id, "title": shared.title or str(shared.chat_id),
                      "username": shared.username or ""})
    nonce = uuid.uuid4().hex[:12]
    await state.update_data(connection_chats=chats, connection_nonce=nonce)
    names = "\n".join(f"• {html.escape(chat['title'])} ({chat['id']})" for chat in chats)
    await owner_answer(message, f"Добавить эти каналы к @{html.escape(bot.username)}?\n\n{names}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [owner_button(text="Да, добавить", callback_data=f"connect-confirm:{nonce}")],
            [owner_button(text="Выбрать ещё канал", callback_data=f"connect-more:{nonce}")],
            [owner_button(text="Отмена", callback_data="cancel")],
        ]))


@router.callback_query(F.data.startswith("connect-confirm:"))
async def connection_confirm(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    data = await state.get_data()
    if (await state.get_state() != ChannelConnectionState.selecting.state or
            (callback.data or "").split(":")[1] != data.get("connection_nonce") or
            not data.get("connection_chats") or
            datetime.fromisoformat(data["connection_expires_at"]) < datetime.now(UTC)):
        await callback.answer("Этот выбор уже закрыт. Выберите каналы заново.", show_alert=True)
        return
    bot = await _get_owned(owner, str(data["connection_bot_id"]))
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    verified = []
    try:
        token = TokenKeyring.parse(get_settings().token_encryption_keys).decrypt(bot.token_ciphertext)
        async with asyncio.timeout(15), Bot(token=token, session=AiohttpSession(timeout=5)) as client:
            for selected in data["connection_chats"]:
                chat = await client.get_chat(selected["id"])
                member = await client.get_chat_member(chat_id=chat.id, user_id=bot.telegram_id)
                if not connection_rights(chat.model_dump(mode="json"), member.model_dump(mode="json")):
                    await callback.answer("Добавьте бота администратором с правом добавления подписчиков.",
                                          show_alert=True)
                    return
                verified.append(chat.model_dump(mode="json"))
        async with session_factory() as session:
            await connect_channels(session, owner_id=owner.id, bot_id=bot.id, chats=verified)
            await session.commit()
    except (TelegramAPIError, TokenDecryptionError, TimeoutError, LookupError):
        await callback.answer("Не удалось проверить каналы. Ничего не подключено. Повторите позже.",
                              show_alert=True)
        return
    await state.clear()
    await send_bot_card(_callback_message(callback), bot)
    await callback.answer("Каналы подключены")


@router.callback_query(F.data.startswith("channels:"))
async def connection_list(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    await state.clear()
    bot = await _get_owned(owner, (callback.data or "").split(":")[1])
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    async with session_factory() as session:
        channels = await bot_channels(session, bot.id)
    rows = [[owner_button(text=f"Отключить: {channel.title[:40]}",
                          callback_data=f"channel-remove:{channel.id}")] for channel in channels]
    rows.append([owner_button(text="К боту", callback_data=f"bot:{bot.id}")])
    await owner_answer(_callback_message(callback), "Проверьте подключённые каналы. Отключение сохраняет историю.",
                       reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data.startswith("channel-remove:"))
async def connection_remove_prompt(callback: CallbackQuery, owner: Owner) -> None:
    try:
        async with session_factory() as session:
            channel = await owned_channel(session, owner.id, int((callback.data or "").split(":")[1]))
    except LookupError:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await owner_answer(_callback_message(callback), f"Отключить «{html.escape(channel.title)}»? История сохранится.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [owner_button(text="Да, отключить", callback_data=f"channel-remove-confirm:{channel.id}")],
            [owner_button(text="Отмена", callback_data=f"channels:{channel.bot_id}")],
        ]))
    await callback.answer()


@router.callback_query(F.data.startswith("channel-remove-confirm:"))
async def connection_remove_confirm(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    try:
        async with session_factory() as session:
            channel_id = int((callback.data or "").split(":")[1])
            channel = await owned_channel(session, owner.id, channel_id)
            bot = await session.get(ManagedBot, channel.bot_id)
            assert bot is not None
            await disconnect_channel(session, owner_id=owner.id, channel_id=channel_id)
            await session.commit()
    except LookupError:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await state.clear()
    await send_bot_card(_callback_message(callback), bot)
    await callback.answer("Канал отключён")


@router.callback_query(F.data.startswith("bot:"))
async def bot_card(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    await state.clear()
    message = _callback_message(callback)
    tail = (callback.data or "").split(":", 1)[1]
    if tail == "add":
        return
    bot = await _get_owned(owner, tail)
    if bot is None:
        await callback.answer("Бот не найден или Вам не принадлежит.", show_alert=True)
        return
    await send_bot_card(message, bot)
    await callback.answer()


async def send_bot_card(message: Message, bot: ManagedBot, *, check_note: str = "") -> None:
    async with session_factory() as session:
        data = await bot_contact_statistics(session, bot.id)
        channels = await bot_channels(session, bot.id)
    channel_text = (
        "\n".join(f"  • {channel.title}" for channel in channels)
        if channels
        else "  ⚠️ Пока не подключено ни одного канала"
    )
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [owner_button(text="Открыть в Gramly", web_app=WebAppInfo(url=f"{get_settings().mini_app_url}?section=bots&bot={bot.id}"), style="primary", emoji_key="important")],
            *([[owner_button(text="Сценарии", callback_data=f"scenario:list:{bot.id}")]] if get_settings().flow_scenarios_enabled else []),
            [
                owner_button(text="Подключить канал", callback_data=f"connect:{bot.id}", emoji_key="channel"),
                owner_button(text="Проверить каналы", callback_data=f"channels:{bot.id}"),
                owner_button(text="Приветствие", callback_data=f"msg:{bot.id}", emoji_key="message"),
            ],
            [
                owner_button(text="Заявки", callback_data=f"requests:{bot.id}", emoji_key="requests"),
                owner_button(text="Обновить токен", callback_data=f"reconnect:{bot.id}", emoji_key="settings"),
            ],
            [
                owner_button(text="Дополнительные настройки", callback_data=f"bot-more:{bot.id}", emoji_key="settings"),
            ],
            *([[owner_button(text="Проверить каналы", callback_data=f"check-channels:{bot.id}", emoji_key="channel")]]
              if any(key.startswith("external_approval:") for key in (bot.delivery_issues or {})) else []),
            [owner_button(text="К списку ботов", callback_data="menu:bots", emoji_key="back")],
            _home_row(),
        ]
    )
    await owner_answer(
        message,
        f"🤖 <b>@{bot.username or bot.display_name}</b>\n<code>{bot.telegram_id}</code>\n\n"
        f"🟢 Живые: <b>{data['live']}</b>\n🔴 Мёртвые: <b>{data['dead']}</b>\n"
        f"📣 Каналы: <b>{len(channels)}</b>\n{channel_text}"
        + (f"\n\n<b>Диагностика</b>\n{html.escape(diagnostics_text(bot))}" if diagnostics_text(bot) else "")
        + (f"\n\n{html.escape(check_note)}" if check_note else ""),
        reply_markup=keyboard,
    )


@router.callback_query(F.data.startswith("check-channels:"))
async def check_conflicting_channels(callback: CallbackQuery, owner: Owner) -> None:
    managed = await _get_owned(owner, (callback.data or "").split(":", 1)[1])
    if managed is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await callback.answer("Проверяю права ботов в каналах…")
    issues = {
        key: value for key, value in (managed.delivery_issues or {}).items()
        if key.startswith("external_approval:") and isinstance(value, dict)
    }
    channels: list[tuple[str, dict[str, Any], Channel]] = []
    async with session_factory() as session:
        for key, issue in issues.items():
            channel_id = issue.get("channel_id")
            channel = await session.get(Channel, channel_id) if isinstance(channel_id, int) else None
            if channel is not None and channel.bot_id == managed.id:
                channels.append((key, issue, channel))
    if not channels:
        await send_bot_card(_callback_message(callback), managed)
        return
    try:
        token = TokenKeyring.parse(get_settings().token_encryption_keys).decrypt(managed.token_ciphertext)
        async with Bot(token=token, session=AiohttpSession(timeout=5)) as client:
            results = await asyncio.gather(*(
                _check_conflict_channel(client, managed, key, issue, channel)
                for key, issue, channel in channels
            ))
    except (TelegramAPIError, TokenDecryptionError, OSError, ValueError):
        results = []
    async with session_factory() as session:
        for key, issue, check in results:
            if check["status"] == "checked" and not check["bots"]:
                await resolve_incident(session, managed.id, key, expected_id=issue.get("id"))
        await session.commit()
    refreshed = await _get_owned(owner, str(managed.id))
    if refreshed is not None:
        note = (
            "Не удалось проверить права каналов. Повторите позже." if not results else
            "Проверка завершена. Конфликт устранён." if not any(
                key.startswith("external_approval:") for key in (refreshed.delivery_issues or {})
            ) else "Конфликт остаётся: другой бот всё ещё может принимать заявки, либо права канала недоступны для проверки."
        )
        await send_bot_card(_callback_message(callback), refreshed, check_note=note)


async def _check_conflict_channel(
    client: Bot, managed: ManagedBot, key: str, issue: dict[str, Any], channel: Channel,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    return key, issue, await competing_admins(client, channel, managed.telegram_id)


@router.callback_query(F.data.startswith("bot-more:"))
async def bot_more(callback: CallbackQuery, owner: Owner) -> None:
    bot = await _get_owned(owner, (callback.data or "").split(":", 1)[1])
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await send_bot_more(_callback_message(callback), bot)
    await callback.answer()


async def send_bot_more(message: Message, bot: ManagedBot) -> None:
    captcha = bool(bot.audience_captcha_enabled)
    await owner_answer(
        message,
        f"<b>Дополнительные настройки · @{html.escape(bot.username or bot.display_name)}</b>\n\n"
        f"Капча для новых подписчиков: <b>{'включена' if captcha else 'выключена'}</b>.\n"
        + ("Новый подписчик добавляется в базу после нажатия настроенной кнопки. Приветствия отправляются независимо от капчи."
           if captcha else "Заявка или личное сообщение сразу добавляет пользователя в базу.")
        + "\nУже добавленные подписчики сохраняются. Текст и кнопку капчи можно изменить в Gramly → Боты → Дополнительные настройки.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [owner_button(
                    text="Выключить капчу" if captcha else "Включить капчу",
                    callback_data=f"bot-captcha:{bot.id}:{int(not captcha)}", emoji_key="settings",
                )],
                [
                    owner_button(text="Прощание", callback_data=f"farewell:{bot.id}", emoji_key="message"),
                    owner_button(text="Ротация", callback_data=f"rotation:{bot.id}", emoji_key="rotation"),
                ],
                [owner_button(text="Статистика", callback_data=f"stats:{bot.id}", emoji_key="analytics")],
                [owner_button(text="Удалить бота", callback_data=f"delete:{bot.id}", emoji_key="delete", style="danger")],
                [owner_button(text="К боту", callback_data=f"bot:{bot.id}", emoji_key="back")],
            ]
        ),
    )


@router.callback_query(F.data.startswith("bot-captcha:"))
async def set_bot_captcha(callback: CallbackQuery, owner: Owner) -> None:
    parts = (callback.data or "").split(":")
    if (len(parts) != 3 or not parts[1].isascii() or not parts[1].isdigit()
            or not 0 < int(parts[1]) < 2**63 or parts[2] not in {"0", "1"}):
        await callback.answer("Некорректная настройка.", show_alert=True)
        return
    async with session_factory() as session:
        bot = await set_audience_captcha(
            session, owner_id=owner.id, bot_id=int(parts[1]), enabled=parts[2] == "1",
        )
        if bot is not None:
            await session.commit()
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await send_bot_more(_callback_message(callback), bot)
    await callback.answer("Капча включена" if bot.audience_captcha_enabled else "Капча выключена")


@router.callback_query(F.data.startswith("reconnect:"))
async def reconnect_bot(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    managed = await _get_owned(owner, (callback.data or "").split(":")[1])
    if managed is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(ReconnectBotState.waiting_for_token)
    await state.set_data({"bot_id": managed.id})
    await owner_answer(_callback_message(callback),
        "Получите новый токен этого же бота в BotFather и отправьте его сюда. "
        "Сообщение с токеном будет удалено. Каналы, цепочки, статистика и настройки автоприёма сохранятся.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [owner_button(text="Отмена", callback_data=f"bot:{managed.id}", emoji_key="back")]]))
    await callback.answer()


@router.message(ReconnectBotState.waiting_for_token, ~F.successful_payment)
async def receive_replacement_token(message: Message, owner: Owner, state: FSMContext) -> None:
    token = (message.text or "").strip()
    try:
        await message.delete()
    except TelegramAPIError:
        pass
    data = await state.get_data()
    managed = await _get_owned(owner, str(data.get("bot_id", "")))
    if managed is None:
        await state.clear()
        await owner_answer(message, "Бот недоступен. Откройте список ботов заново.")
        return
    settings = get_settings()
    try:
        async with Bot(token, session=AiohttpSession(timeout=15)) as probe:
            identity = await probe.get_me()
        if identity.id != managed.telegram_id:
            await owner_answer(message, "Это токен другого бота. Пришлите новый токен выбранного бота.")
            return
        await configure_customer_webhook(managed, token, settings)
        keyring = TokenKeyring.parse(settings.token_encryption_keys)
        async with session_factory() as session:
            current = await session.scalar(select(ManagedBot).where(
                ManagedBot.id == managed.id, ManagedBot.owner_id == owner.id, ManagedBot.is_active.is_(True)
            ).with_for_update(key_share=True))
            if current is None:
                raise ValueError("Bot access changed")
            await resolve_incident(session, current.id, "invalid_bot_token")
            current.token_ciphertext = keyring.encrypt(token)
            current.key_version = keyring.current_version
            current.webhook_configured = True
            await session.commit()
            managed = current
    except (TelegramAPIError, ValueError):
        await owner_answer(message, "Токен не удалось подтвердить. Проверьте его в BotFather и попробуйте снова.")
        return
    await state.clear()
    await owner_answer(message, "Токен обновлён. Новые события обрабатываются; старые приветствия не пересылаем.")
    await send_bot_card(message, managed)


@router.callback_query(F.data.startswith("msg:"))
async def set_message(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    message = _callback_message(callback)
    bot = await _get_owned(owner, (callback.data or "").split(":")[1])
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    async with session_factory() as session:
        flow = await ensure_default_welcome_flow(session, bot.id, owner.id)
        draft = await open_draft(session, owner.id, flow.id, owner.telegram_id)
    await state.clear()
    await send_chain_editor(message, owner, draft.id)
    await callback.answer()


@router.callback_query(F.data.startswith("farewell:"))
async def set_farewell(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    message = _callback_message(callback)
    bot = await _get_owned(owner, (callback.data or "").split(":")[1])
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    async with session_factory() as session:
        flow = await ensure_default_farewell_flow(session, bot.id, owner.id)
        draft = await open_draft(session, owner.id, flow.id, owner.telegram_id)
    await state.clear()
    await send_chain_editor(message, owner, draft.id)
    await callback.answer()


async def send_chain_editor(
    message: Message,
    owner: Owner,
    version_id: int,
    *,
    edit: bool = False,
) -> None:
    async with session_factory() as session:
        snapshot = await draft_snapshot(session, owner.id, version_id)
        max_steps = await owner_flow_step_limit(session, owner.id, snapshot.flow.kind)
        max_files = await owner_flow_attachment_limit(session, owner.id)
        _, used_files = await _flow_usage(session, version_id)
        bot = await session.get(ManagedBot, snapshot.flow.bot_id)
        channel_query = select(Channel).where(
            Channel.bot_id == snapshot.flow.bot_id,
            Channel.is_active.is_(True),
        )
        if snapshot.flow.assignment_mode == "selected":
            channel_query = channel_query.where(
                Channel.id.in_(
                    select(FlowChannelAssignment.channel_id).where(
                        FlowChannelAssignment.flow_id == snapshot.flow.id
                    )
                )
            )
        assigned_channels = list((await session.scalars(channel_query)).all())
        per_channel = await channel_approval_enabled(session)
        approval_channels = (
            [
                (channel, approval_settings(bot, channel, enabled=per_channel)[0])
                for channel in assigned_channels
            ]
            if bot
            else []
        )
    is_farewell = snapshot.flow.kind == "farewell"
    lines = [
        "⚡ <b>Редактор сценария</b>"
        if snapshot.flow.kind == "scenario"
        else "👋 <b>Редактор прощальной цепочки</b>"
        if is_farewell
        else "💬 <b>Редактор приветственной цепочки</b>",
        f"\nЧерновик версии <b>{snapshot.version.version}</b>",
        f"Первое сообщение: <b>{_format_delay(snapshot.version.first_delay_seconds)}</b>",
    ]
    lines.append(f"Лимит цепочки: до {max_steps} сообщений и до {max_files} файлов.")
    if len(snapshot.steps) > max_steps:
        lines.append(
            "⚠️ Business закончился: новые приветствия отправляют первые 5 сообщений. "
            "Для сохранения полной цепочки и отправки всех шагов продлите Business."
        )
    if used_files > max_files:
        lines.append(
            "⚠️ Business закончился: новые доставки используют первые 5 файлов. "
            "Для отправки всех вложений продлите Business."
        )
    if snapshot.flow.kind == "welcome":
        timeline = flow_timeline_seconds(snapshot.version, snapshot.steps)
        if timeline <= JOIN_REQUEST_MAX_TIMELINE_SECONDS:
            lines.append(
                f"✅ <b>До 4 минут — отправим до принятия заявки.</b> Хронометраж: {_format_delay(timeline)}."
            )
        else:
            lines.append(
                f"🔐 <b>Больше 4 минут — потребуется разрешение пользователя.</b> "
                f"Хронометраж: {_format_delay(timeline)}."
            )
            lines.append(
                "\nTelegram разрешает писать по заявке только несколько минут. Gramly сразу "
                "попросит человека разрешить сообщения от вашего бота. После подтверждения бот "
                "продолжит цепочку с настроенными интервалами. Приём заявки зависит от настроек канала. Это служебное "
                "сообщение не является шагом цепочки."
            )
            auto_approve = any(enabled for _, enabled in approval_channels)
            lines.append(
                "\n⚙️ Автопринятие: "
                f"<b>{'включено' if auto_approve else 'выключено'}</b>. "
                + (
                    "Без подтверждения заявка будет принята по настройкам канала, но цепочка не запустится."
                    if auto_approve
                    else "Без подтверждения заявка останется ожидающей, а ссылка будет действовать 24 часа."
                )
            )
            lines.append(
                "\n🧾 <b>Служебное сообщение:</b>\n"
                "«Ваша заявка в канал получена. Разрешите боту отправлять сообщения»\n"
                "Кнопки: «✅ Продолжить и вступить» и «↗️ Открыть бота»."
            )
            missing_invite = [channel.title for channel in assigned_channels if not channel.can_invite_users]
            if auto_approve and missing_invite:
                preview = ", ".join(missing_invite[:3])
                suffix = "…" if len(missing_invite) > 3 else ""
                lines.append(
                    f"\n⚠️ Боту нужно право приглашать пользователей: <b>{html.escape(preview)}{suffix}</b>."
                )
    rows: list[list[TelegramInlineKeyboardButton]] = []
    if not is_farewell and assigned_channels:
        lines.append("\n<b>Приём заявок по каналам</b>")
        for channel, enabled in approval_channels:
            lines.append(f"{html.escape(channel.title)}: {'автоматически' if enabled else 'вручную'}")
    if snapshot.steps:
        lines.append("")
        elapsed = snapshot.version.first_delay_seconds
        for index, step in enumerate(snapshot.steps, start=1):
            kind = str(step.payload.get("type") or "message")
            moment = "Сразу" if elapsed == 0 else f"Через {_format_delay(elapsed)}"
            lines.append(f"{index}. <b>{kind}</b> · {moment}")
            rows.append(
                [
                    owner_button(
                        text=f"{index} · {kind}",
                        callback_data=f"chain:step:{version_id}:{step.id}",
                    )
                ]
            )
            if index < len(snapshot.steps):
                elapsed += step.delay_after_seconds
    else:
        lines.append("\nПока нет шагов. Добавьте первое сообщение.")
    rows.extend(
        [
            *(
                [
                    [
                        owner_button(text="➕ Добавить шаг", callback_data=f"chain:add:{version_id}"),
                        owner_button(text="👁 Предпросмотр", callback_data=f"chain:preview:{version_id}"),
                    ]
                ]
                if len(snapshot.steps) < max_steps
                else [
                    [
                        owner_button(text="👁 Предпросмотр", callback_data=f"chain:preview:{version_id}"),
                    ]
                ]
            ),
            [
                owner_button(
                    text="🎨 Цвет кнопок цепочки",
                    callback_data=f"chain-color:{version_id}",
                ),
            ],
            [
                owner_button(
                    text="⏱ Задержка первого сообщения",
                    callback_data=f"chain:delay-input:{version_id}:first",
                ),
            ],
            [
                owner_button(
                    text="📣 Назначить каналам",
                    callback_data=f"chain:assign:{version_id}",
                )
            ],
            [
                owner_button(
                    text="🚀 Опубликовать",
                    callback_data=f"chain:publish:{version_id}:{snapshot.version.edit_revision}",
                    style="primary",
                )
            ],
            [owner_button(text="← К боту", callback_data=f"bot:{snapshot.flow.bot_id}")],
            _home_row(),
        ]
    )
    if snapshot.flow.kind == "scenario":
        from .models import FlowScenario
        async with session_factory() as session:
            scenario_id = await session.scalar(select(FlowScenario.id).where(FlowScenario.flow_id == snapshot.flow.id))
        rows = [row for row in rows if not any((button.callback_data or "").startswith("chain:assign:") for button in row)]
        if scenario_id is not None:
            rows.insert(-1, [owner_button(text="Настройки сценария", callback_data=f"scenario:view:{scenario_id}")])
    sender = edit_with_ui_fallback if edit else owner_answer
    await sender(message, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("chain-color:"))
async def chain_color(callback: CallbackQuery, owner: Owner) -> None:
    parts = (callback.data or "").split(":")
    if len(parts) not in {2, 3, 4} or not parts[1].isdigit():
        await callback.answer("Некорректная цепочка", show_alert=True)
        return
    version_id = int(parts[1])
    try:
        async with session_factory() as session:
            snapshot = await draft_snapshot(session, owner.id, version_id)
            if len(parts) >= 3:
                await check_draft_revision(session, owner.id, int(parts[3]) if len(parts) == 4 else None, version_id=version_id)
                await set_chain_button_style(session, owner.id, version_id, None if parts[2] == "individual" else parts[2])
    except ContentValidationError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    if len(parts) >= 3:
        await send_chain_editor(_callback_message(callback), owner, version_id)
        await callback.answer("Цвет сохранён в черновике")
        return
    labels = {"default": "Стандартный", "primary": "Синий", "success": "Зелёный", "danger": "Красный"}
    current = labels.get(snapshot.version.button_style or "", "Индивидуальные цвета кнопок")
    rows = [[owner_button(text=label, callback_data=f"chain-color:{version_id}:{style}:{snapshot.version.edit_revision}", style=style, emoji_key="settings")]
            for style, label in labels.items()]
    rows.append([owner_button(text="Индивидуальные цвета", callback_data=f"chain-color:{version_id}:individual:{snapshot.version.edit_revision}")])
    rows.append([owner_button(text="Назад к цепочке", callback_data=f"chain:editor:{version_id}", emoji_key="back")])
    await owner_answer(_callback_message(callback), f"<b>Цвет кнопок цепочки</b>\n\nСейчас: {current}.\nВыбранный цвет применяется ко всем кнопкам этой версии, включая добавленные позже. Другие цепочки не изменятся. Для реальных доставок опубликуйте черновик.", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data.startswith("chain:add:"))
async def add_chain_step(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    message = _callback_message(callback)
    version_id = int((callback.data or "").split(":")[2])
    try:
        async with session_factory() as session:
            snapshot = await draft_snapshot(session, owner.id, version_id)
            max_steps = await owner_flow_step_limit(session, owner.id, snapshot.flow.kind)
            max_files = await owner_flow_attachment_limit(session, owner.id)
            _, used_files = await _flow_usage(session, version_id)
    except ContentValidationError:
        await callback.answer("Черновик уже недоступен.", show_alert=True)
        return
    if len(snapshot.steps) >= max_steps:
        await callback.answer(
            f"Доступно до {max_steps} сообщений. Для 6–20 сообщений требуется Business.",
            show_alert=True,
        )
        return
    await state.set_state(WelcomeMessageState.waiting_for_message)
    await state.set_data(
        {
            "bot_id": snapshot.flow.bot_id,
            "version_id": version_id,
            "expected_revision": snapshot.version.edit_revision,
            "composer_mode": "add",
            "composer_items": [],
            "composer_attachments": [],
            "composer_max_files": max(0, max_files - used_files),
        }
    )
    await owner_answer(
        message,
        "➕ <b>Новый шаг</b>\n\nОтправляйте сюда текст, отдельные файлы или целый альбом "
        "в нужном порядке. Gramly соберёт их в одно логическое сообщение. Когда всё добавите, "
        "нажмите «Готово».\n\nФорматирование и Premium Emoji сохранятся без преобразования.\n\n"
        "Персонализация необязательна: добавьте <code>{name}</code> только там, "
        "где нужно подставить имя нового участника.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    owner_button(
                        text="✅ Готово",
                        callback_data="chain:compose-done",
                        style="success",
                    )
                ],
                [owner_button(text="❌ Отмена", callback_data="chain:compose-cancel")],
            ]
        ),
    )
    await callback.answer()


def _composer_summary(data: dict[str, Any]) -> str:
    items = list(data.get("composer_items") or [])
    attachments = list(data.get("composer_attachments") or [])
    text_count = sum(1 for item in items if item.get("kind") == "message")
    return (
        f"Сейчас в шаге: <b>{text_count}</b> текстовых элементов и "
        f"<b>{len(attachments)}</b> файлов. "
        f"Мест для файлов: <b>{max(0, int(data.get('composer_max_files', 5)) - len(attachments))}</b>."
    )


def _composer_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                owner_button(
                    text="👁 Предпросмотр",
                    callback_data="chain:compose-done",
                )
            ],
            [
                owner_button(text="🔘 Добавить кнопки", callback_data="chain:compose-buttons"),
                owner_button(text="➕ Ещё сообщение", callback_data="chain:compose-more"),
            ],
            [owner_button(text="✅ Сохранить", callback_data="chain:compose-save", style="success")],
            [owner_button(text="❌ Отмена", callback_data="chain:compose-cancel")],
        ]
    )


@router.callback_query(F.data == "chain:compose-more")
async def continue_composer(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(WelcomeMessageState.waiting_for_message)
    await callback.answer("Отправьте следующий текст или файл")


@router.callback_query(F.data == "chain:compose-buttons")
async def configure_staged_buttons(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if not data.get("composer_items"):
        await callback.answer("Сначала отправьте текст или файл", show_alert=True)
        return
    await state.set_state(WelcomeButtonState.waiting_for_buttons)
    await state.update_data(return_to_composer=True)
    await owner_answer(
        _callback_message(callback),
        "🔘 <b>Кнопки этого сообщения</b>\n\n"
        "Каждый ряд — с новой строки, соседние кнопки разделяйте символом <code>|</code>.\n"
        "Формат: <code>Название - https://example.com</code>.\n"
        "После ссылок Gramly покажет понятный выбор цвета для каждой кнопки.",
        reply_markup=_one_button("Назад", "chain:compose-back"),
    )
    await callback.answer()


def _merge_attachment_payload(media: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    result = dict(media)
    raw_native_payload = result.get("payload")
    native_payload: dict[str, Any] = (
        dict(raw_native_payload) if isinstance(raw_native_payload, dict) else {}
    )
    result["payload"] = {**payload, **native_payload}
    return result


@router.message(WelcomeMessageState.waiting_for_message, ~F.successful_payment)
async def receive_welcome(message: Message, owner: Owner, state: FSMContext) -> None:
    if message.content_type not in SUPPORTED_CONTENT:
        await owner_answer(message, "Этот тип сообщения нельзя безопасно воспроизвести.")
        return
    data = await state.get_data()
    bot = await _get_owned(owner, str(data.get("bot_id", "")))
    version_id = int(data.get("version_id") or 0)
    if bot is None or not version_id:
        await state.clear()
        await owner_answer(message, "Сессия настройки устарела. Откройте бота ещё раз.")
        return
    settings = get_settings()
    storage = ObjectStorage(settings)
    media: dict[str, Any] | None = None
    import_notice = ""
    try:
        imported_keyboard = _import_url_keyboard(message)
        if imported_keyboard:
            import_notice = "\n\nКнопки-ссылки сохранены и появятся в конце шага."
            if message.reply_markup and any(not b.url for row in message.reply_markup.inline_keyboard for b in row):
                import_notice += " Действия другого бота не переносятся — сохранены только URL-кнопки."
        elif message.forward_origin or message.reply_markup:
            import_notice = (
                "\n\nTelegram не передал переносимые кнопки-ссылки. После сохранения откройте "
                "«Кнопки» у шага и добавьте их вручную: Название - https://example.com."
            )
        media = await download_message_media(
            cast(Bot, message.bot), message, storage, f"welcome-bots/{bot.public_id}/messages", owner_id=bot.owner_id
        )
        payload = serialize_message(message)
        data = await state.get_data()
        composer_items = list(data.get("composer_items") or [])
        composer_attachments = list(data.get("composer_attachments") or [])
        if media and len(composer_attachments) >= int(data.get("composer_max_files", 5)):
            raise ContentValidationError("Лимит файлов цепочки исчерпан. Удалите вложение или продлите Business.")
        if media:
            attachment_index = len(composer_attachments)
            composer_attachments.append(_merge_attachment_payload(media, payload))
            composer_items.append(
                {"kind": "attachment", "attachment_index": attachment_index}
            )
            await state.update_data(
                composer_items=composer_items,
                composer_attachments=composer_attachments,
            )
        else:
            composer_items.append({"kind": "message", "payload": payload})
            await state.update_data(composer_items=composer_items)
        if imported_keyboard:
            await state.update_data(composer_keyboard=imported_keyboard)
    except (ValueError, MediaTooLargeError, ContentValidationError) as exc:
        if media:
            await storage.delete_many(await _unreferenced_media([str(media["storage_key"])]))
        await owner_answer(message, f"⚠️ {exc}")
        return
    except Exception:
        if media:
            await storage.delete_many(await _unreferenced_media([str(media["storage_key"])]))
        logger.exception("Could not save welcome message bot_id=%s", bot.id)
        await owner_answer(message, "Не удалось сохранить сообщение целиком. Попробуйте ещё раз.")
        return
    latest = await state.get_data()
    await owner_answer(
        message,
        f"✅ Элемент добавлен. {_composer_summary(latest)}\n\n"
        f"Можно отправить следующий элемент или завершить шаг.{import_notice}",
        reply_markup=_composer_markup(),
    )


async def _delete_staged_media(data: dict[str, Any]) -> None:
    keys = [
        str(item.get("storage_key"))
        for item in list(data.get("composer_attachments") or [])
        if item.get("storage_key")
    ]
    for album_item in list(data.get("album_items") or []):
        media = album_item.get("media") if isinstance(album_item, dict) else None
        if isinstance(media, dict) and media.get("storage_key"):
            keys.append(str(media["storage_key"]))
    if keys:
        await ObjectStorage(get_settings()).delete_many(await _unreferenced_media(sorted(set(keys))))


@router.callback_query(F.data == "chain:compose-cancel")
async def cancel_composer(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    data = await state.get_data()
    try:
        await _delete_staged_media(data)
    except Exception:
        logger.exception("Could not clean cancelled composer media")
    version_id = int(data.get("version_id") or 0)
    await state.clear()
    if version_id:
        await send_chain_editor(_callback_message(callback), owner, version_id, edit=True)
    await callback.answer("Изменения отменены")


async def _send_staged_preview(message: Message, owner: Owner, data: dict[str, Any]) -> None:
    payload = {"type": "composite", "sequence": list(data.get("composer_items") or [])}
    attachments = [
        AttachmentSpec(
            media_type=str(item["media_type"]),
            storage_key=str(item["storage_key"]),
            original_name=str(item.get("original_name") or ""),
            mime_type=str(item.get("mime_type") or ""),
            size=int(item.get("size") or 0),
            payload=item.get("payload") if isinstance(item.get("payload"), dict) else None,
        )
        for item in list(data.get("composer_attachments") or [])
    ]
    storage = ObjectStorage(get_settings())
    for operation in compile_step(payload, attachments, keyboard=data.get("composer_keyboard")):
        await send_compiled_operation(
            cast(Bot, message.bot),
            message.chat.id,
            operation.operation_type,
            operation.payload,
            operation.media,
            storage,
            first_name=owner.first_name,
            on_sent=track_preview,
        )


@router.callback_query(F.data == "chain:compose-done")
async def finish_composer(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    data = await state.get_data()
    items = list(data.get("composer_items") or [])
    if not items:
        await callback.answer("Сначала добавьте текст или файл.", show_alert=True)
        return
    await callback.answer("Готовлю предпросмотр…")
    try:
        await _send_staged_preview(_callback_message(callback), owner, data)
    except (TelegramAPIError, ObjectStorageError, OSError):
        logger.exception("Could not preview staged composer version_id=%s", data.get("version_id"))
        await owner_answer(
            _callback_message(callback),
            "⚠️ Telegram не смог воспроизвести будущий шаг. Исправьте последний элемент "
            "или отмените создание — сохранённая цепочка пока не изменилась.",
            reply_markup=_composer_markup(),
        )
        return
    await state.set_state(WelcomeMessageState.waiting_for_confirmation)
    action = "заменить выбранный шаг" if data.get("composer_mode") == "replace" else "добавить шаг"
    await owner_answer(
        _callback_message(callback),
        "🔎 Предпросмотр показан временными сообщениями рядом с этим экраном. "
        f"При возврате они исчезнут. Подтвердите, чтобы {action}.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    owner_button(
                        text="✅ Подтвердить",
                        callback_data="chain:compose-confirm",
                        style="success",
                    )
                ],
                [owner_button(text="Назад к редактированию", callback_data="chain:compose-back", emoji_key="back")],
                [owner_button(text="❌ Отмена", callback_data="chain:compose-cancel")],
            ]
        ),
    )


@router.callback_query(F.data == "chain:compose-back")
async def back_to_composer(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(WelcomeMessageState.waiting_for_message)
    await owner_answer(
        _callback_message(callback),
        f"Продолжим редактирование. {_composer_summary(await state.get_data())}\n\n"
        "Отправьте следующий элемент или нажмите «Готово», чтобы проверить результат.",
        reply_markup=_composer_markup(),
    )
    await callback.answer()


@router.callback_query(F.data == "chain:compose-confirm")
async def confirm_composer(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    data = await state.get_data()
    version_id = int(data.get("version_id") or 0)
    payload = {"type": "composite", "sequence": list(data.get("composer_items") or [])}
    attachments = list(data.get("composer_attachments") or [])
    orphaned_keys: list[str] = []
    try:
        async with session_factory() as session:
            await check_draft_revision(session, owner.id, data.get("expected_revision"), version_id=version_id)
            if data.get("composer_mode") == "replace":
                orphaned_keys = await replace_draft_step(
                    session,
                    owner.id,
                    int(data.get("step_id") or 0),
                    payload,
                    attachments,
                )
            else:
                step = await add_draft_step(
                    session,
                    owner.id,
                    version_id,
                    payload,
                    attachments,
                    delay_after_seconds=1,
                )
            if data.get("composer_keyboard"):
                step_id = int(data["step_id"]) if data.get("composer_mode") == "replace" else step.id
                await replace_step_keyboard(session, owner.id, step_id, data["composer_keyboard"])
    except ContentValidationError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    if orphaned_keys:
        try:
            await ObjectStorage(get_settings()).delete_many(await _unreferenced_media(orphaned_keys))
        except Exception:
            logger.exception("Could not delete replaced composer media")
    await state.clear()
    await owner_answer(
        _callback_message(callback),
        "✅ Шаг сохранён в черновике. Опубликованная цепочка пока не изменилась.",
    )
    await send_chain_editor(_callback_message(callback), owner, version_id)
    await callback.answer("Сохранено")


@router.callback_query(F.data == "chain:compose-save")
async def save_composer(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    data = await state.get_data()
    if not data.get("composer_items"):
        await callback.answer("Сначала добавьте текст или файл", show_alert=True)
        return
    await confirm_composer(callback, owner, state)


@router.callback_query(F.data.startswith("chain:step:"))
async def chain_step(callback: CallbackQuery, owner: Owner) -> None:
    message = _callback_message(callback)
    _, _, raw_version, raw_step = (callback.data or "").split(":")
    version_id, step_id = int(raw_version), int(raw_step)
    try:
        async with session_factory() as session:
            snapshot = await draft_snapshot(session, owner.id, version_id)
            preview_operations = await compile_preview_operations(
                session,
                [item for item in snapshot.steps if item.id == step_id],
            )
    except ContentValidationError:
        await callback.answer("Черновик уже недоступен.", show_alert=True)
        return
    step = next((item for item in snapshot.steps if item.id == step_id), None)
    if step is None:
        await callback.answer("Шаг не найден.", show_alert=True)
        return
    is_final_step = step.position == max(item.position for item in snapshot.steps)
    sequence = step.payload.get("sequence")
    has_text = step.payload.get("type") == "text" or (
        isinstance(sequence, list)
        and any(
            isinstance(item, dict)
            and item.get("kind") == "message"
            and isinstance(item.get("payload"), dict)
            and item["payload"].get("type", "text") == "text"
            for item in sequence
        )
    )
    action_rows: list[list[TelegramInlineKeyboardButton]] = [
            [
                owner_button(text="Выше", callback_data=f"chain:move:{version_id}:{step_id}:-1:{snapshot.version.edit_revision}", emoji_key="back"),
                owner_button(text="Ниже", callback_data=f"chain:move:{version_id}:{step_id}:1:{snapshot.version.edit_revision}", emoji_key="next"),
                owner_button(text="Копия", callback_data=f"chain:copy:{version_id}:{step_id}:{snapshot.version.edit_revision}", emoji_key="copy"),
            ],
    ]
    if not is_final_step:
        action_rows.append(
            [
                owner_button(
                    text="⏱ Изменить задержку",
                    callback_data=f"chain:delay-input:{version_id}:{step_id}",
                ),
            ]
        )
    action_rows.extend(
        [
            [
                owner_button(
                    text="✏️ Изменить содержимое",
                    callback_data=f"chain:replace:{version_id}:{step_id}",
                )
            ],
            [owner_button(text="🔘 Клавиатура", callback_data=f"chain:buttons:{version_id}:{step_id}")],
            [owner_button(text="🗑 Удалить", callback_data=f"chain:delete:{version_id}:{step_id}:{snapshot.version.edit_revision}")],
            [owner_button(text="← К цепочке", callback_data=f"chain:editor:{version_id}")],
        ]
    )
    if has_text:
        enabled = step.payload.get("link_preview_enabled", True) is not False
        action_rows.insert(
            -2,
            [owner_button(
                text=f"Превью ссылок: {'включено' if enabled else 'выключено'}",
                callback_data=f"chain:link-preview:{version_id}:{step_id}:{int(not enabled)}:{snapshot.version.edit_revision}",
                emoji_key="settings",
            )],
        )
    keyboard = InlineKeyboardMarkup(inline_keyboard=action_rows)
    await callback.answer("Показываю шаг…")
    storage = ObjectStorage(get_settings())
    try:
        for operation in preview_operations:
            await send_compiled_operation(
                cast(Bot, message.bot),
                message.chat.id,
                operation.operation_type,
                operation.payload,
                operation.media,
                storage,
                first_name=owner.first_name,
                on_sent=track_preview,
            )
    except (TelegramAPIError, ObjectStorageError, OSError):
        logger.exception("Could not preview selected draft step step_id=%s", step_id)
        await owner_answer(
            message,
            "⚠️ Не удалось воспроизвести этот шаг. Данные черновика не изменены.",
        )
    await owner_answer(
        message,
        f"<b>Шаг {step.position + 1}</b> · {step.payload.get('type', 'message')}\n"
        + (
            "Финальное сообщение · задержка после него не нужна."
            if is_final_step
            else f"Задержка до следующего: <b>{_format_delay(step.delay_after_seconds)}</b>"
        ),
        reply_markup=keyboard,
    )


@router.callback_query(F.data.startswith("chain:link-preview:"))
async def toggle_step_link_preview(callback: CallbackQuery, owner: Owner) -> None:
    parts = (callback.data or "").split(":")
    _, _, raw_version, raw_step, raw_enabled = parts[:5]
    version_id, step_id = int(raw_version), int(raw_step)
    try:
        async with session_factory() as session:
            await check_draft_revision(session, owner.id, int(parts[5]) if len(parts) == 6 else None, step_id=step_id)
            await set_step_link_preview(session, owner.id, step_id, raw_enabled == "1")
    except ContentValidationError:
        await callback.answer("Шаг изменился. Откройте цепочку заново.", show_alert=True)
        return
    await send_chain_editor(_callback_message(callback), owner, version_id)
    await callback.answer("Настройка предпросмотра сохранена")


@router.callback_query(F.data.startswith("chain:replace:"))
async def replace_chain_step(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    _, _, raw_version, raw_step = (callback.data or "").split(":")
    version_id, step_id = int(raw_version), int(raw_step)
    try:
        async with session_factory() as session:
            snapshot = await draft_snapshot(session, owner.id, version_id)
            max_files = await owner_flow_attachment_limit(session, owner.id)
            _, used_files = await _flow_usage(session, version_id)
            old_files = int(await session.scalar(
                select(func.count(ContentAttachment.id)).where(ContentAttachment.step_id == step_id)
            ) or 0)
    except ContentValidationError:
        await callback.answer("Черновик уже недоступен.", show_alert=True)
        return
    if not any(item.id == step_id for item in snapshot.steps):
        await callback.answer("Шаг не найден.", show_alert=True)
        return
    await state.set_state(WelcomeMessageState.waiting_for_message)
    await state.set_data(
        {
            "bot_id": snapshot.flow.bot_id,
            "version_id": version_id,
            "expected_revision": snapshot.version.edit_revision,
            "step_id": step_id,
            "composer_mode": "replace",
            "composer_items": [],
            "composer_attachments": [],
            "composer_max_files": max(0, max_files - used_files + old_files),
        }
    )
    await owner_answer(
        _callback_message(callback),
        "✏️ <b>Новое содержимое шага</b>\n\n"
        "Соберите замену из текста, отдельных файлов или альбома и нажмите «Готово». "
        "Старый шаг останется неизменным до финального подтверждения; его позиция, задержка "
        "и кнопки сохранятся.",
        reply_markup=_composer_markup(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("chain:editor:"))
async def chain_editor_callback(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    await state.clear()
    await send_chain_editor(
        _callback_message(callback),
        owner,
        int((callback.data or "").split(":")[2]),
        edit=True,
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^chain:(move|copy|delete):"))
async def mutate_chain(callback: CallbackQuery, owner: Owner) -> None:
    message = _callback_message(callback)
    parts = (callback.data or "").split(":")
    action, version_id = parts[1], int(parts[2])
    orphaned_keys: list[str] = []
    try:
        async with session_factory() as session:
            revision_index = 5 if action == "move" else 4
            await check_draft_revision(session, owner.id, int(parts[revision_index]) if len(parts) > revision_index else None, version_id=version_id)
            if action == "move":
                await move_step(session, owner.id, int(parts[3]), int(parts[4]))
            elif action == "copy":
                await copy_step(session, owner.id, int(parts[3]))
            elif action == "delete":
                orphaned_keys = await delete_step(session, owner.id, int(parts[3]))
    except ContentValidationError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    if action == "delete" and orphaned_keys:
        try:
            await ObjectStorage(get_settings()).delete_many(await _unreferenced_media(orphaned_keys))
        except Exception:
            logger.exception("Could not delete orphaned draft media step_id=%s", parts[3])
    await send_chain_editor(message, owner, version_id)
    await callback.answer("Сохранено")


@router.callback_query(F.data.startswith("chain:delay-input:"))
async def request_chain_delay(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    parts = (callback.data or "").split(":")
    version_id = int(parts[2])
    target = parts[3]
    try:
        async with session_factory() as session:
            snapshot = await draft_snapshot(session, owner.id, version_id)
    except ContentValidationError:
        await callback.answer("Черновик уже недоступен.", show_alert=True)
        return
    if target == "first":
        current = snapshot.version.first_delay_seconds
        label = "Задержка первого сообщения"
        step_id = None
    else:
        step_id = int(target)
        step = next((item for item in snapshot.steps if item.id == step_id), None)
        if step is None:
            await callback.answer("Шаг не найден.", show_alert=True)
            return
        current = step.delay_after_seconds
        label = f"Задержка после шага {step.position + 1}"
    await state.set_state(ChainDelayState.waiting_for_delay)
    await state.update_data(version_id=version_id, step_id=step_id, expected_revision=snapshot.version.edit_revision)
    await owner_answer(
        _callback_message(callback),
        _delay_prompt(label, current),
        reply_markup=_one_button("❌ Отмена", f"chain:editor:{version_id}"),
    )
    await callback.answer()


@router.message(ChainDelayState.waiting_for_delay, ~F.successful_payment)
async def receive_chain_delay(message: Message, owner: Owner, state: FSMContext) -> None:
    if not message.text:
        await owner_answer(message, "⚠️ Отправьте задержку обычным текстом, например <code>01:30</code>.")
        return
    try:
        seconds = parse_delay(message.text)
    except DelayParseError as exc:
        await owner_answer(message, f"⚠️ {html.escape(str(exc))}. Сохранённая задержка не изменилась.")
        return
    data = await state.get_data()
    version_id = int(data.get("version_id") or 0)
    step_id = data.get("step_id")
    try:
        async with session_factory() as session:
            await check_draft_revision(session, owner.id, data.get("expected_revision"), version_id=version_id)
            if step_id is None:
                await set_first_delay(session, owner.id, version_id, seconds)
            else:
                await set_step_delay(session, owner.id, int(step_id), seconds)
    except DraftConflictError as exc:
        await owner_answer(message, html.escape(str(exc)), reply_markup=_one_button("Открыть цепочку", f"chain:editor:{version_id}"))
        return
    except ContentValidationError:
        await state.clear()
        await owner_answer(message, "⚠️ Черновик уже недоступен. Откройте цепочку заново.")
        return
    await state.clear()
    await owner_answer(message, f"✅ Задержка сохранена: <code>{format_delay_clock(seconds)}</code>.")
    await send_chain_editor(message, owner, version_id)


@router.callback_query(F.data.startswith("chain:publish:"))
async def publish_chain(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    message = _callback_message(callback)
    version_id = int((callback.data or "").split(":")[2])
    try:
        async with session_factory() as session:
            parts = (callback.data or "").split(":")
            await check_draft_revision(session, owner.id, int(parts[3]) if len(parts) == 4 else None, version_id=version_id)
            version = await publish_draft(session, owner.id, version_id)
            snapshot_flow_id = version.flow_id
            flow = await session.get(ContentFlow, snapshot_flow_id)
    except ContentValidationError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await state.clear()
    await owner_answer(
        message,
        f"🚀 <b>Цепочка опубликована</b> · версия {version.version}\n\n"
        f"Новые {'события сценария' if flow and flow.kind == 'scenario' else 'уходы' if flow and flow.kind == 'farewell' else 'вступления'} уже используют эту версию. "
        "Текущие доставки сохраняют свой snapshot.",
        reply_markup=_one_button("← К боту", f"bot:{flow.bot_id}" if flow else "bots:0"),
    )
    await callback.answer("Опубликовано")


async def send_rotation_screen(message: Message, owner: Owner, bot_id: int) -> None:
    async with session_factory() as session:
        access = await access_for_owner(session, owner.id)
        channels = await owner_rotation_channels(session, owner.id)
        statistics = await rotation_statistics(session, owner.id)
    if not access.entitlements.get("rotation", False):
        await owner_answer(
            message,
            "🔄 <b>Ротация каналов</b>\n\nРотация временно приостановлена. "
            "Настройки и статистика сохранены.",
            reply_markup=_one_button("← К боту", f"bot:{bot_id}"),
        )
        return
    rows = [
        [
            owner_button(
                text=("★ " if rotation.is_priority else "☆ ") + channel.title[:40],
                callback_data=f"rot-priority:{channel.id}:{bot_id}",
            )
        ]
        for rotation, channel in channels
    ]
    rows.append([owner_button(text="← К боту", callback_data=f"bot:{bot_id}")])
    await owner_answer(
        message,
        "🔄 <b>Ротация каналов</b>\n\n"
        "Все подключённые каналы участвуют в общем Business-пуле. "
        "Звездой можно отметить до 7 своих приоритетных каналов.\n\n"
        f"Показы: <b>{statistics['impressions']}</b>\n"
        f"Подтверждённые подписки: <b>{statistics['conversions']}</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("rotation:"))
async def rotation_screen(callback: CallbackQuery, owner: Owner) -> None:
    bot = await _get_owned(owner, (callback.data or "").split(":")[1])
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await send_rotation_screen(_callback_message(callback), owner, bot.id)
    await callback.answer()


@router.callback_query(F.data.startswith("rot-priority:"))
async def toggle_rotation_priority(callback: CallbackQuery, owner: Owner) -> None:
    _, raw_channel_id, raw_bot_id = (callback.data or "").split(":")
    channel_id, bot_id = int(raw_channel_id), int(raw_bot_id)
    try:
        async with session_factory() as session:
            channels = await owner_rotation_channels(session, owner.id)
            target = next((item for item in channels if item[1].id == channel_id), None)
            if target is None:
                raise ValueError("Channel not found")
            await set_priority_channel(
                session,
                owner_id=owner.id,
                channel_id=channel_id,
                priority=not target[0].is_priority,
            )
    except ValueError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await send_rotation_screen(_callback_message(callback), owner, bot_id)
    await callback.answer("Сохранено")


@router.callback_query(F.data.startswith("chain:preview:"))
async def preview_chain(callback: CallbackQuery, owner: Owner) -> None:
    message = _callback_message(callback)
    version_id = int((callback.data or "").split(":")[2])
    try:
        async with session_factory() as session:
            snapshot = await draft_snapshot(session, owner.id, version_id)
            step_operations = [
                (index, await compile_preview_operations(session, [step]))
                for index, step in enumerate(snapshot.steps, start=1)
            ]
    except ContentValidationError:
        await callback.answer("Черновик уже недоступен.", show_alert=True)
        return
    await owner_answer(
        message,
        "👁 <b>Предпросмотр цепочки</b>\n\n"
        "Ниже — реальные Telegram-вызовы будущей доставки. Задержки в preview пропущены.\n\n"
        "Управление остаётся в этом сообщении. При следующем действии временные сообщения "
        "предпросмотра будут удалены.\n\n"
        "✨ Premium Emoji здесь отправляет @gramlyHelloBot, а в рабочей цепочке — ваш "
        "клиентский бот. Для Premium Emoji владелец каждого отправляющего бота должен "
        "иметь Telegram Premium.",
        reply_markup=_one_button("Закрыть предпросмотр", f"chain:editor:{version_id}"),
    )
    legacy_sticker = any(
        operation.operation_type == "sticker"
        and operation.media
        and not isinstance(operation.media[0].get("payload", {}).get("telegram_native"), dict)
        for _, operations in step_operations
        for operation in operations
    )
    if legacy_sticker:
        await owner_answer(
            message,
            "⚠️ <b>В цепочке есть стикер старого формата.</b>\n\n"
            "Он продолжит отправляться файлом, но Premium-анимация не гарантируется. "
            "Удалите старый шаг и отправьте исходный стикер заново, чтобы Gramly сохранил "
            "Telegram-native данные.",
            reply_markup=_one_button(
                "♻️ Переимпортировать стикер", f"chain:add:{version_id}"
            ),
        )
    storage = ObjectStorage(get_settings())
    for step_number, operations in step_operations:
        for operation_number, operation in enumerate(operations, start=1):
            try:
                delivery_result = await send_compiled_operation(
                    cast(Bot, message.bot),
                    message.chat.id,
                    operation.operation_type,
                    operation.payload,
                    operation.media,
                    storage,
                    first_name=owner.first_name,
                    on_sent=track_preview,
                )
                if delivery_result.downgraded:
                    await owner_answer(
                        message,
                        f"⚠️ <b>Шаг {step_number}, элемент {operation_number}: Telegram "
                        "заменил Premium Emoji обычным.</b>\n\n"
                        "Данные emoji сохранены правильно, но Telegram не подтвердил Premium-доступ "
                        "владельца @gramlyHelloBot. Проверьте активную Premium-подписку у аккаунта, "
                        "которому бот принадлежит в BotFather.",
                    )
            except (ObjectStorageError, OSError):
                logger.exception(
                    "Could not materialize preview media version_id=%s step=%s operation=%s",
                    version_id,
                    step_number,
                    operation_number,
                )
                await owner_answer(
                    message,
                    f"🛠 <b>Шаг {step_number}, элемент {operation_number}: медиа временно "
                    "недоступно.</b>\n\nШаг сохранён. Повторите предпросмотр через минуту.",
                )
            except TelegramAPIError as exc:
                logger.exception(
                    "Could not preview draft version_id=%s step=%s operation=%s",
                    version_id,
                    step_number,
                    operation_number,
                )
                await owner_answer(
                    message,
                    f"⚠️ <b>Шаг {step_number}, элемент {operation_number}: Telegram отклонил "
                    "отправку.</b>\n\nПроверьте файл, Premium-доступ владельца бота и клавиатуру. "
                    f"Код ответа: <code>{html.escape(type(exc).__name__)}</code>.",
                )
            except ValueError as exc:
                logger.warning(
                    "Invalid preview operation version_id=%s step=%s operation=%s error=%s",
                    version_id,
                    step_number,
                    operation_number,
                    exc,
                )
                await owner_answer(
                    message,
                    f"⚠️ Шаг {step_number}, элемент {operation_number}: "
                    f"{html.escape(str(exc))}",
                )
    await callback.answer()


@router.callback_query(F.data == "required-channel:check")
async def verify_required_channel(callback: CallbackQuery, owner: Owner) -> None:
    async with session_factory() as session:
        result = await check_required_membership(
            session,
            cast(Bot, callback.bot),
            owner,
            force=True,
        )
    if result.allowed:
        await edit_with_ui_fallback(
            _callback_message(callback),
            "✅ <b>Подписка подтверждена</b>\n\nGramlyHello снова полностью доступен.",
            reply_markup=await main_keyboard(),
        )
        await callback.answer("Доступ открыт")
        return
    await callback.answer(
        "Не удалось проверить Telegram. Повторите через минуту."
        if result.temporarily_unavailable
        else "Сначала подпишитесь на канал.",
        show_alert=True,
    )


@router.chat_member()
async def required_channel_membership_update(update: ChatMemberUpdated) -> None:
    async with session_factory() as session:
        await record_required_membership_update(session, update)


def _toggle_channel_assignment(
    assignment_mode: str,
    selected: set[int],
    channel_id: int,
) -> tuple[set[int], str]:
    if assignment_mode == "all":
        return {channel_id}, "Канал назначен"
    updated = set(selected)
    if channel_id in updated:
        updated.remove(channel_id)
        return updated, "Назначение снято"
    updated.add(channel_id)
    return updated, "Канал назначен"


async def send_assignment_screen(message: Message, owner: Owner, version_id: int, page: int = 0) -> None:
    async with session_factory() as session:
        snapshot = await draft_snapshot(session, owner.id, version_id)
        channels = await bot_channels(session, snapshot.flow.bot_id)
        selected = set(
            await session.scalars(
                select(FlowChannelAssignment.channel_id).where(
                    FlowChannelAssignment.flow_id == snapshot.flow.id
                )
            )
        )
    page_size = 15
    pages = max(1, (len(channels) + page_size - 1) // page_size)
    page = max(0, min(page, pages - 1))
    visible_channels = channels[page * page_size : (page + 1) * page_size]
    rows = [
        [
            owner_button(
                text=("Все каналы · выбрано" if snapshot.flow.assignment_mode == "all" else "Все каналы"),
                emoji_key="success" if snapshot.flow.assignment_mode == "all" else "channel",
                callback_data=f"chain:assign-all:{version_id}:{page}:{snapshot.version.edit_revision}",
            )
        ]
    ]
    rows.extend(
        [
            [
                owner_button(
                    text=f"{channel.title}{' · выбран' if channel.id in selected else ''}",
                    emoji_key="success" if channel.id in selected else "channel",
                    callback_data=f"chain:assign-toggle:{version_id}:{channel.id}:{page}:{snapshot.version.edit_revision}",
                )
            ]
            for channel in visible_channels
        ]
    )
    if pages > 1:
        rows.append(
            [
                owner_button(text="Назад", callback_data=f"chain:assign:{version_id}:{max(0, page - 1)}", emoji_key="back"),
                owner_button(text=f"{page + 1}/{pages}", callback_data="noop"),
                owner_button(
                    text="Далее",
                    callback_data=f"chain:assign:{version_id}:{min(pages - 1, page + 1)}",
                ),
            ]
        )
    rows.append(
        [
            owner_button(
                text="✅ Готово · к цепочке",
                callback_data=f"chain:editor:{version_id}",
                style="success",
            )
        ]
    )
    await edit_with_ui_fallback(
        message,
        "📣 <b>Назначение цепочки</b>\n\n"
        "Выберите все каналы либо конкретный набор. Новые подключённые каналы "
        "автоматически получают цепочку только в режиме «Все каналы».",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("chain:assign:"))
async def chain_assign(callback: CallbackQuery, owner: Owner) -> None:
    parts = (callback.data or "").split(":")
    await send_assignment_screen(
        _callback_message(callback),
        owner,
        int(parts[2]),
        int(parts[3]) if len(parts) > 3 else 0,
    )
    await callback.answer()


@router.callback_query(F.data == "noop")
async def noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data.startswith("owner-ui-page:"))
async def owner_screen_page(callback: CallbackQuery) -> None:
    await show_owner_ui_page(int((callback.data or "").split(":")[1]))
    await callback.answer()


@router.callback_query(F.data.startswith("chain:assign-all:"))
async def chain_assign_all(callback: CallbackQuery, owner: Owner) -> None:
    parts = (callback.data or "").split(":")
    version_id = int(parts[2])
    page = int(parts[3]) if len(parts) > 3 else 0
    try:
        async with session_factory() as session:
            snapshot = await draft_snapshot(session, owner.id, version_id)
            await check_draft_revision(session, owner.id, int(parts[4]) if len(parts) == 5 else None, version_id=version_id)
            await set_flow_assignments(session, owner.id, snapshot.flow.id, None)
    except ContentValidationError:
        await callback.answer("Черновик уже недоступен.", show_alert=True)
        return
    await send_assignment_screen(_callback_message(callback), owner, version_id, page)
    await callback.answer("Назначено всем каналам")


@router.callback_query(F.data.startswith("chain:assign-toggle:"))
async def chain_assign_toggle(callback: CallbackQuery, owner: Owner) -> None:
    parts = (callback.data or "").split(":")
    _, _, raw_version, raw_channel = parts[:4]
    version_id, channel_id = int(raw_version), int(raw_channel)
    page = int(parts[4]) if len(parts) > 4 else 0
    try:
        async with session_factory() as session:
            snapshot = await draft_snapshot(session, owner.id, version_id)
            await check_draft_revision(session, owner.id, int(parts[5]) if len(parts) == 6 else None, version_id=version_id)
            selected = set(
                await session.scalars(
                    select(FlowChannelAssignment.channel_id).where(
                        FlowChannelAssignment.flow_id == snapshot.flow.id
                    )
                )
            )
            selected, result_message = _toggle_channel_assignment(
                snapshot.flow.assignment_mode,
                selected,
                channel_id,
            )
            await set_flow_assignments(session, owner.id, snapshot.flow.id, sorted(selected))
    except ContentValidationError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await send_assignment_screen(_callback_message(callback), owner, version_id, page)
    await callback.answer(result_message)


@router.callback_query(F.data.startswith("chain:buttons:"))
async def configure_chain_buttons(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    message = _callback_message(callback)
    _, _, raw_version, raw_step = (callback.data or "").split(":")
    version_id, step_id = int(raw_version), int(raw_step)
    try:
        async with session_factory() as session:
            snapshot = await draft_snapshot(session, owner.id, version_id)
    except ContentValidationError:
        await callback.answer("Черновик уже недоступен.", show_alert=True)
        return
    if not any(item.id == step_id for item in snapshot.steps):
        await callback.answer("Шаг не найден.", show_alert=True)
        return
    await state.set_state(WelcomeButtonState.waiting_for_buttons)
    await state.update_data(version_id=version_id, step_id=step_id, expected_revision=snapshot.version.edit_revision)
    await owner_answer(
        message,
        "🔘 <b>Кнопки-ссылки</b>\n\n"
        "Добавьте кнопки под сообщением в формате:\n"
        "<code>Название - https://example.com</code>\n\n"
        "Каждая новая строка — отдельный ряд:\n"
        "<code>Открыть сайт - https://gramly.tech\n"
        "Telegram - https://t.me/gramly</code>\n\n"
        "Чтобы поставить до трёх кнопок в один ряд, разделите их символом <code>|</code>:\n"
        "<code>Каталог - https://example.com/catalog | "
        "Поддержка - https://example.com/help</code>\n\n"
        "Можно добавить до <b>3 кнопок в ряд</b> и до <b>15 рядов</b>. "
        "Ссылка должна начинаться с <code>http://</code> или <code>https://</code>.\n\n"
        "Цвет каждой кнопки выберете на следующем экране.\n\n"
        "Отправьте <code>удалить</code>, чтобы убрать все кнопки.",
        reply_markup=_one_button("❌ Отмена", f"chain:editor:{version_id}"),
    )
    await callback.answer()


def _parse_keyboard_definition(raw: str) -> dict[str, Any] | None:
    if raw.strip().lower() == "удалить":
        return None
    rows: list[list[dict[str, str]]] = []
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        raise ContentValidationError("Добавьте хотя бы одну кнопку")
    for row_index, raw_line in enumerate(lines, start=1):
        row: list[dict[str, str]] = []
        for button_index, raw_definition in enumerate(raw_line.split("|"), start=1):
            definition = raw_definition.strip()
            location = f"Ряд {row_index}, кнопка {button_index}"
            if not definition:
                raise ContentValidationError(f"{location}: уберите лишний символ |")
            parts = definition.rsplit(" - ", 2)
            color_names = {
                "стандартный": "default", "синий": "primary",
                "зелёный": "success", "зеленый": "success", "красный": "danger",
            }
            style = "default"
            if len(parts) == 3 and parts[2].strip().lower() in color_names:
                text_value, url, color = parts
                style = color_names[color.strip().lower()]
            elif len(parts) >= 2:
                text_value, url = " - ".join(parts[:-1]), parts[-1]
            else:
                raise ContentValidationError(
                    f"{location}: используйте формат «Название - https://example.com»"
                )
            row.append(
                {
                    "text": text_value.strip(),
                    "action_type": "url",
                    "value": url.strip(),
                    "style": style,
                }
            )
        rows.append(row)
    return validate_step_keyboard(
        {"kind": "inline", "settings": {"resize_keyboard": True}, "rows": rows}
    )


def _ru_count(value: int, one: str, few: str, many: str) -> str:
    if value % 100 in range(11, 15):
        word = many
    elif value % 10 == 1:
        word = one
    elif value % 10 in range(2, 5):
        word = few
    else:
        word = many
    return f"{value} {word}"


def _keyboard_button_locations(keyboard: dict[str, Any]) -> list[tuple[int, int]]:
    return [
        (row_index, button_index)
        for row_index, row in enumerate(keyboard.get("rows") or [])
        for button_index, _button in enumerate(row)
    ]


def _button_color_picker(
    keyboard: dict[str, Any], index: int
) -> tuple[str, InlineKeyboardMarkup]:
    locations = _keyboard_button_locations(keyboard)
    row_index, button_index = locations[index]
    button = keyboard["rows"][row_index][button_index]
    labels = {
        "default": "Стандартная",
        "primary": "Синяя",
        "success": "Зелёная",
        "danger": "Красная",
    }
    color_rows = [
        [
            owner_button(
                text=label,
                callback_data=f"chain:button-style:{style}",
                style=style,
            )
        ]
        for style, label in labels.items()
    ]
    navigation: list[TelegramInlineKeyboardButton] = []
    if index > 0:
        navigation.append(owner_button(text="Назад", callback_data="chain:button-style-prev"))
    if index + 1 < len(locations):
        navigation.append(owner_button(text="Дальше", callback_data="chain:button-style-next"))
    if navigation:
        color_rows.append(navigation)
    color_rows.append(
        [owner_button(text="Сохранить кнопки", callback_data="chain:button-style-save", style="success")]
    )
    color_rows.append(
        [owner_button(text="Отмена", callback_data="chain:button-style-cancel")]
    )
    current = labels.get(str(button.get("style") or "default"), "Стандартная")
    preview = ""
    if index + 1 == len(locations):
        preview_rows = []
        for row in keyboard["rows"]:
            preview_rows.append(
                " · ".join(
                    f"[{labels.get(str(item.get('style') or 'default'), 'Стандартная')}] "
                    f"{html.escape(str(item.get('text') or 'Без названия'))}"
                    for item in row
                )
            )
        preview = "\n\n<b>Итоговый предпросмотр</b>\n" + "\n".join(preview_rows)
    text = (
        f"🎨 <b>Цвет кнопки {index + 1} из {len(locations)}</b>\n\n"
        f"Кнопка: <b>{html.escape(str(button.get('text') or 'Без названия'))}</b>\n"
        f"Сейчас: <b>{current}</b>\n\n"
        "Выберите цвет. После выбора Gramly автоматически откроет следующую кнопку. "
        "Telegram адаптирует оттенок к теме пользователя."
        f"{preview}"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=color_rows)


async def _show_button_color_picker(message: Message, state: FSMContext, *, edit: bool) -> None:
    data = await state.get_data()
    keyboard = cast(dict[str, Any], data.get("pending_keyboard") or {})
    locations = _keyboard_button_locations(keyboard)
    if not locations:
        await owner_answer(message, "⚠️ Кнопки не найдены. Введите их ещё раз.")
        await state.set_state(WelcomeButtonState.waiting_for_buttons)
        return
    async with session_factory() as session:
        common_style = await session.scalar(select(ContentFlowVersion.button_style).where(
            ContentFlowVersion.id == int(data.get("version_id") or 0)))
    if common_style is not None:
        await owner_answer(message, "У цепочки выбран общий цвет. Он применяется ко всем кнопкам. "
            "Индивидуальные цвета доступны после отключения общего цвета в редакторе цепочки.",
            reply_markup=_one_button("Сохранить кнопки", "chain:button-style-save"))
        return
    index = min(max(int(data.get("button_color_index") or 0), 0), len(locations) - 1)
    await state.update_data(button_color_index=index)
    text, markup = _button_color_picker(keyboard, index)
    sender = edit_with_ui_fallback if edit else owner_answer
    await sender(message, text, reply_markup=markup)


@router.callback_query(
    WelcomeButtonState.choosing_colors,
    F.data.startswith("chain:button-style:"),
)
async def choose_button_color(callback: CallbackQuery, state: FSMContext) -> None:
    style = (callback.data or "").rsplit(":", 1)[-1]
    if style not in {"default", "primary", "success", "danger"}:
        await callback.answer("Неизвестный цвет", show_alert=True)
        return
    data = await state.get_data()
    keyboard = cast(dict[str, Any], data.get("pending_keyboard") or {})
    locations = _keyboard_button_locations(keyboard)
    index = int(data.get("button_color_index") or 0)
    if not locations or index >= len(locations):
        await callback.answer("Кнопки устарели, введите их заново", show_alert=True)
        return
    row_index, button_index = locations[index]
    keyboard["rows"][row_index][button_index]["style"] = style
    await state.update_data(
        pending_keyboard=keyboard,
        button_color_index=min(index + 1, len(locations) - 1),
    )
    await _show_button_color_picker(_callback_message(callback), state, edit=True)
    await callback.answer("Цвет выбран")


@router.callback_query(
    WelcomeButtonState.choosing_colors,
    F.data.in_({"chain:button-style-prev", "chain:button-style-next"}),
)
async def move_button_color_picker(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    index = int(data.get("button_color_index") or 0)
    index += -1 if (callback.data or "").endswith("prev") else 1
    await state.update_data(button_color_index=index)
    await _show_button_color_picker(_callback_message(callback), state, edit=True)
    await callback.answer()


@router.callback_query(
    WelcomeButtonState.choosing_colors,
    F.data == "chain:button-style-save",
)
async def save_button_colors(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    data = await state.get_data()
    keyboard = cast(dict[str, Any] | None, data.get("pending_keyboard"))
    if keyboard is None:
        await callback.answer("Кнопки не найдены", show_alert=True)
        return
    version_id = int(data.get("version_id") or 0)
    step_id = int(data.get("step_id") or 0)
    if data.get("return_to_composer"):
        await state.update_data(
            composer_keyboard=keyboard,
            pending_keyboard=None,
            return_to_composer=False,
        )
        await state.set_state(WelcomeMessageState.waiting_for_message)
        await edit_with_ui_fallback(
            _callback_message(callback),
            "✅ Кнопки и цвета добавлены. Отправьте следующий элемент или сохраните сообщение.",
            reply_markup=_composer_markup(),
        )
    else:
        try:
            async with session_factory() as session:
                await check_draft_revision(session, owner.id, data.get("expected_revision"), version_id=version_id)
                await replace_step_keyboard(session, owner.id, step_id, keyboard)
        except ContentValidationError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        await state.clear()
        await send_chain_editor(_callback_message(callback), owner, version_id)
    await callback.answer("Кнопки сохранены")


@router.callback_query(
    WelcomeButtonState.choosing_colors,
    F.data == "chain:button-style-cancel",
)
async def cancel_button_colors(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    data = await state.get_data()
    if data.get("return_to_composer"):
        await state.update_data(pending_keyboard=None, return_to_composer=False)
        await state.set_state(WelcomeMessageState.waiting_for_message)
        await edit_with_ui_fallback(
            _callback_message(callback),
            "Оформление кнопок отменено. Продолжайте собирать сообщение.",
            reply_markup=_composer_markup(),
        )
    else:
        version_id = int(data.get("version_id") or 0)
        await state.clear()
        await send_chain_editor(_callback_message(callback), owner, version_id, edit=True)
    await callback.answer("Без изменений")


@router.message(WelcomeButtonState.waiting_for_buttons, ~F.successful_payment)
async def receive_chain_buttons(message: Message, owner: Owner, state: FSMContext) -> None:
    data = await state.get_data()
    version_id, step_id = int(data.get("version_id") or 0), int(data.get("step_id") or 0)
    if message.text is None:
        await owner_answer(
            message,
            "⚠️ Отправьте кнопки одним текстовым сообщением в формате "
            "<code>Название - https://example.com</code>.",
        )
        return
    try:
        keyboard = _parse_keyboard_definition(message.text)
        if keyboard is not None:
            await state.update_data(pending_keyboard=keyboard, button_color_index=0)
            await state.set_state(WelcomeButtonState.choosing_colors)
            await _show_button_color_picker(message, state, edit=False)
            return
        if data.get("return_to_composer"):
            await state.update_data(composer_keyboard=None, return_to_composer=False)
        else:
            async with session_factory() as session:
                await check_draft_revision(session, owner.id, data.get("expected_revision"), version_id=version_id)
                await replace_step_keyboard(session, owner.id, step_id, None)
    except ContentValidationError as exc:
        await owner_answer(message, f"⚠️ {exc}")
        return
    if data.get("return_to_composer"):
        await state.set_state(WelcomeMessageState.waiting_for_message)
        result = "✅ Кнопки добавлены. Отправьте следующий элемент или сохраните сообщение."
        await owner_answer(message, result, reply_markup=_composer_markup())
        return
    await state.clear()
    if keyboard is None:
        result = "✅ Все кнопки шага удалены."
    else:
        row_count = len(keyboard["rows"])
        button_count = sum(len(row) for row in keyboard["rows"])
        result = (
            f"✅ Сохранено: {_ru_count(button_count, 'кнопка', 'кнопки', 'кнопок')} "
            f"в {_ru_count(row_count, 'ряду', 'рядах', 'рядах')}."
        )
    await owner_answer(message, result)
    await send_chain_editor(message, owner, version_id)


async def send_delay_screen(message: Message, bot: ManagedBot, kind: str) -> None:
    if kind == "approval":
        async with session_factory() as session:
            owner = await session.get(Owner, bot.owner_id)
        if owner is not None:
            await send_requests_screen(message, owner, bot)
        return
    value = bot.welcome_delay_seconds
    title = "Задержка приветственного сообщения" if kind == "welcome" else "Задержка принятия"
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                owner_button(
                    text="✏️ Ввести задержку",
                    callback_data=f"bot-delay-input:{kind}:{bot.id}",
                )
            ],
            [owner_button(text="✅ Готово", callback_data=f"bot:{bot.id}")],
        ]
    )
    await owner_answer(
        message,
        f"⏱ <b>{title}</b>\n\nТекущее значение: <b>{_format_delay(value)}</b>",
        reply_markup=keyboard,
    )


@router.callback_query(F.data.startswith("show-wdelay:"))
async def show_welcome_delay(callback: CallbackQuery, owner: Owner) -> None:
    message = _callback_message(callback)
    bot = await _get_owned(owner, (callback.data or "").split(":")[1])
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await send_delay_screen(message, bot, "welcome")
    await callback.answer()


@router.callback_query(F.data.startswith("bot-delay-input:"))
async def request_bot_delay(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    _, kind, raw_id = (callback.data or "").split(":")
    bot = await _get_owned(owner, raw_id)
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    if kind not in {"welcome", "approval"}:
        await callback.answer("Неизвестная настройка.", show_alert=True)
        return
    if kind == "approval":
        await send_requests_screen(_callback_message(callback), owner, bot)
        await callback.answer("Выберите канал")
        return
    current = bot.welcome_delay_seconds
    await state.set_state(BotDelayState.waiting_for_delay)
    await state.set_data({"bot_id": bot.id, "delay_kind": kind})
    await owner_answer(
        _callback_message(callback),
        _delay_prompt(
            "Задержка приветственного сообщения" if kind == "welcome" else "Задержка принятия заявки",
            current,
        ),
        reply_markup=_one_button("❌ Отмена", f"bot:{bot.id}"),
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^(wdelay|adelay):"))
async def legacy_delay_button(callback: CallbackQuery, owner: Owner) -> None:
    """Keep already-sent keyboards usable without preserving the increment UX."""

    prefix, raw_id, _raw_delta = (callback.data or "").split(":")
    bot = await _get_owned(owner, raw_id)
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await send_delay_screen(
        _callback_message(callback),
        bot,
        "welcome" if prefix == "wdelay" else "approval",
    )
    await callback.answer("Введите точное значение")


@router.message(BotDelayState.waiting_for_delay, ~F.successful_payment)
async def receive_bot_delay(message: Message, owner: Owner, state: FSMContext) -> None:
    if not message.text:
        await owner_answer(message, "⚠️ Отправьте задержку обычным текстом, например <code>05:30</code>.")
        return
    try:
        value = parse_delay(message.text)
    except DelayParseError as exc:
        await owner_answer(message, f"⚠️ {html.escape(str(exc))}. Сохранённое значение не изменилось.")
        return
    data = await state.get_data()
    bot = await _get_owned(owner, str(data.get("bot_id") or ""))
    kind = str(data.get("delay_kind") or "")
    if bot is None or kind not in {"welcome", "approval"}:
        await state.clear()
        await owner_answer(message, "⚠️ Сессия настройки устарела. Откройте бота заново.")
        return
    if kind == "approval":
        await state.clear()
        await send_requests_screen(message, owner, bot)
        return
    field = "welcome_delay_seconds"
    async with session_factory() as session:
        await update_delay(session, bot.id, field, value)
    setattr(bot, field, value)
    await state.clear()
    await owner_answer(message, f"✅ Задержка сохранена: <code>{format_delay_clock(value)}</code>.")
    await send_delay_screen(message, bot, kind)


async def send_requests_screen(message: Message, owner: Owner, bot: ManagedBot, page: int = 0) -> None:
    async with session_factory() as session:
        channels = await bot_channels(session, bot.id)
        enabled = await channel_approval_enabled(session)
        counts = await channel_request_counts(session, bot.id)
    page = max(0, min(page, max(0, (len(channels) - 1) // 8)))
    rows = (
        [
            [
                owner_button(
                    text=f"{channel.title[:38]} · {'вкл' if channel.auto_approve else 'выкл'}",
                    callback_data=f"approval-channel:{channel.id}",
                    emoji_key="channel",
                )
            ]
            for channel in channels[page * 8 : (page + 1) * 8]
        ]
        if enabled
        else []
    )
    paging = []
    if page:
        paging.append(
            owner_button(text="Назад", callback_data=f"requests:{bot.id}:{page - 1}", emoji_key="back")
        )
    if (page + 1) * 8 < len(channels):
        paging.append(
            owner_button(text="Далее", callback_data=f"requests:{bot.id}:{page + 1}", emoji_key="next")
        )
    if paging:
        rows.append(paging)
    rows.append([owner_button(text="К боту", callback_data=f"bot:{bot.id}", emoji_key="back")])
    active = sum(approval_settings(bot, channel, enabled=enabled)[0] for channel in channels)
    text = (
        f"<b>Приём заявок · @{html.escape(bot.username)}</b>\n\n"
        f"Автоприём: <b>{active} из {len(channels)} каналов</b>\n"
        f"Ожидают вручную: <b>{sum(value[0] for value in counts.values())}</b>\n"
        "Выберите канал: режим и задержка настраиваются отдельно."
    )
    if not channels:
        text += "\n\nПодключите канал к боту, чтобы настроить приём заявок."
    elif not enabled:
        text += "\n\nНастройки по каналам появятся после завершения обновления."
    await owner_answer(message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("requests:"))
async def requests_screen(callback: CallbackQuery, owner: Owner) -> None:
    parts = (callback.data or "").split(":")
    bot = await _get_owned(owner, parts[1])
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await send_requests_screen(
        _callback_message(callback), owner, bot, int(parts[2]) if len(parts) > 2 else 0
    )
    await callback.answer()


async def send_channel_approval_screen(message: Message, owner: Owner, channel_id: int) -> None:
    async with session_factory() as session:
        channel = await owned_channel(session, owner.id, channel_id)
        counts = (await channel_request_counts(session, channel.bot_id)).get(channel.id, (0, 0))
        enabled = await channel_approval_enabled(session)
        backlog_processing = await session.get(ChannelApprovalBatch, channel.id) is not None
    if not enabled:
        await owner_answer(message, "Настройки по каналам появятся после завершения обновления.")
        return
    rows = []
    if channel.can_invite_users or channel.auto_approve:
        target = int(not channel.auto_approve)
        rows.append(
            [
                owner_button(
                    text="Выключить автоприём" if channel.auto_approve else "Включить автоприём",
                    callback_data=f"channel-approval-set:{channel.id}:{channel.approval_revision}:{target}:0",
                    emoji_key="requests",
                )
            ]
        )
    rows += [
        [
            owner_button(
                text="Изменить задержку",
                callback_data=f"channel-approval-delay:{channel.id}",
                emoji_key="timer",
            )
        ],
        [
            owner_button(
                text="Проверить права",
                callback_data=f"channel-approval-rights:{channel.id}",
                emoji_key="channel",
            )
        ],
        [owner_button(text="К каналам", callback_data=f"requests:{channel.bot_id}", emoji_key="back")],
    ]
    text = (
        f"<b>{html.escape(channel.title)} · Приём заявок</b>\n\n"
        f"Автоприём: <b>{'включён' if channel.auto_approve else 'выключен'}</b>\n"
        f"Задержка: <b>{_format_delay(channel.approval_delay_seconds)}</b>\n"
        f"Ожидают вручную: <b>{counts[0]}</b> · В очереди: <b>{counts[1]}</b>\n\n"
        "<blockquote>Задержка отсчитывается от подачи заявки. Короткое приветствие завершим перед принятием.</blockquote>"
    )
    if not channel.can_invite_users:
        text += "\nНужно право приглашать пользователей. Выдайте его боту и нажмите «Проверить права»."
    if backlog_processing:
        text += "\nПрименяем настройки к накопленным заявкам. Можно продолжать работу."
    await owner_answer(message, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("approval-channel:"))
async def channel_approval_screen(callback: CallbackQuery, owner: Owner) -> None:
    try:
        await send_channel_approval_screen(
            _callback_message(callback), owner, int((callback.data or "").split(":")[1])
        )
    except LookupError:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await callback.answer()


@router.callback_query(F.data.startswith("channel-approval-set:"))
async def channel_approval_set(callback: CallbackQuery, owner: Owner) -> None:
    _, raw_id, raw_revision, raw_target, raw_include = (callback.data or "").split(":")
    channel_id, revision, target = int(raw_id), int(raw_revision), bool(int(raw_target))
    try:
        async with session_factory() as session:
            channel = await owned_channel(session, owner.id, channel_id)
            count = (await channel_request_counts(session, channel.bot_id)).get(channel.id, (0, 0))[0]
            if target and count and raw_include == "0" and not channel.auto_approve:
                rows = [
                    [
                        owner_button(
                            text="Только новые",
                            callback_data=f"channel-approval-set:{channel_id}:{revision}:1:new",
                            emoji_key="requests",
                        )
                    ],
                    [
                        owner_button(
                            text=f"Новые и накопленные · {count}",
                            callback_data=f"channel-approval-set:{channel_id}:{revision}:1:all",
                            emoji_key="requests",
                        )
                    ],
                    [
                        owner_button(
                            text="Отмена", callback_data=f"approval-channel:{channel_id}", emoji_key="back"
                        )
                    ],
                ]
                await owner_answer(
                    _callback_message(callback),
                    f"<b>{html.escape(channel.title)}</b>\n\nОжидающих заявок: <b>{count}</b>. Какие принимать автоматически?",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                )
                await callback.answer()
                return
            await set_channel_approval(
                session,
                owner_id=owner.id,
                channel_id=channel_id,
                auto_approve=target,
                approval_delay_seconds=channel.approval_delay_seconds,
                revision=revision,
                include_pending=raw_include == "all",
            )
            await session.commit()
    except ApprovalConflict as exc:
        await callback.answer(str(exc), show_alert=True)
        await send_channel_approval_screen(_callback_message(callback), owner, channel_id)
        return
    except (LookupError, ValueError) as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Сохранено")
    await send_channel_approval_screen(_callback_message(callback), owner, channel_id)


@router.callback_query(F.data.startswith("channel-approval-delay:"))
async def channel_approval_delay(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    channel_id = int((callback.data or "").split(":")[1])
    try:
        async with session_factory() as session:
            channel = await owned_channel(session, owner.id, channel_id)
    except LookupError:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(ChannelApprovalDelayState.waiting_for_delay)
    await state.set_data({"channel_id": channel_id, "revision": channel.approval_revision})
    await owner_answer(
        _callback_message(callback),
        _delay_prompt(f"Принятие заявки · {html.escape(channel.title)}", channel.approval_delay_seconds),
        reply_markup=_one_button("Отмена", f"approval-channel:{channel_id}"),
    )
    await callback.answer()


@router.message(ChannelApprovalDelayState.waiting_for_delay, ~F.successful_payment)
async def receive_channel_approval_delay(message: Message, owner: Owner, state: FSMContext) -> None:
    data = await state.get_data()
    channel_id = int(data["channel_id"])
    try:
        delay = parse_delay(message.text or "")
        async with session_factory() as session:
            channel = await owned_channel(session, owner.id, channel_id)
            await set_channel_approval(
                session,
                owner_id=owner.id,
                channel_id=channel_id,
                auto_approve=channel.auto_approve,
                approval_delay_seconds=delay,
                revision=int(data["revision"]),
            )
            await session.commit()
    except ApprovalConflict as exc:
        await state.clear()
        await owner_answer(
            message,
            html.escape(str(exc)),
            reply_markup=_one_button("Открыть настройки", f"approval-channel:{channel_id}"),
        )
        return
    except (LookupError, ValueError) as exc:
        await owner_answer(
            message,
            html.escape(str(exc)),
            reply_markup=_one_button("Отмена", f"approval-channel:{channel_id}"),
        )
        return
    await state.clear()
    await send_channel_approval_screen(message, owner, channel_id)


@router.callback_query(F.data.startswith("channel-approval-rights:"))
async def channel_approval_rights(callback: CallbackQuery, owner: Owner) -> None:
    channel_id = int((callback.data or "").split(":")[1])
    try:
        async with session_factory() as session:
            channel = await owned_channel(session, owner.id, channel_id)
            bot = await session.get(ManagedBot, channel.bot_id)
            assert bot is not None
        token = TokenKeyring.parse(get_settings().token_encryption_keys).decrypt(bot.token_ciphertext)
        async with Bot(token=token, session=AiohttpSession(timeout=5)) as client:
            member = await client.get_chat_member(chat_id=channel.telegram_id, user_id=bot.telegram_id)
        can_invite = str(member.status) == "creator" or (
            str(member.status) == "administrator" and bool(getattr(member, "can_invite_users", False))
        )
        async with session_factory() as session:
            channel = await owned_channel(session, owner.id, channel_id)
            channel.can_invite_users = can_invite
            await session.commit()
    except (LookupError, TelegramAPIError, TokenDecryptionError):
        await callback.answer("Не удалось проверить права. Повторите позже.", show_alert=True)
        return
    await callback.answer("Проверено")
    await send_channel_approval_screen(_callback_message(callback), owner, channel_id)


@router.callback_query(F.data.startswith("approval-delay:"))
@router.callback_query(F.data.startswith("toggle-approval:"))
async def legacy_approval_screen(callback: CallbackQuery, owner: Owner) -> None:
    bot = await _get_owned(owner, (callback.data or "").split(":")[1])
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await send_requests_screen(_callback_message(callback), owner, bot)
    await callback.answer("Выберите канал")


LANGUAGE_NAMES = {
    "ru": "🇷🇺 Русский",
    "en": "🇺🇸 Английский",
    "uk": "🇺🇦 Украинский",
    "ar": "🇸🇦 Арабский",
    "unknown": "🏳️ Не определён",
}


@router.callback_query(F.data.startswith("stats:"))
async def stats_screen(callback: CallbackQuery, owner: Owner) -> None:
    message = _callback_message(callback)
    bot = await _get_owned(owner, (callback.data or "").split(":")[1])
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    async with session_factory() as session:
        data = await bot_statistics(session, bot.id)
    languages = (
        "\n".join(
            f"{LANGUAGE_NAMES.get(row['language_code'], '🌐 ' + row['language_code'])}: <b>{row['total']}</b>"
            for row in data["languages"]
        )
        or "—"
    )
    await owner_answer(
        message,
        f"📊 <b>Статистика · @{bot.username}</b>\n\n"
        f"Каналы: <b>{data['channels']}</b>\nЗаявки: <b>{data['join_requests']}</b>\n"
        f"Вступления / контакты: <b>{data['total']}</b>\n\n"
        f"Доставки: <b>{data['deliveries']}</b>\n✅ Успешно: <b>{data['delivered']}</b>\n"
        f"⚠️ Частично: <b>{data['partial']}</b>\n❌ Ошибки цепочек: <b>{data['failed']}</b>\n"
        f"🚫 Нельзя написать первым: <b>{data['unreachable']}</b>\n"
        f"Ошибки отдельных операций: <b>{data['operation_errors']}</b>\n\n"
        f"🟢 Доступные контакты: <b>{data['live']}</b>\n"
        f"🔴 Мёртвые: <b>{data['dead']}</b>\n⚪️ Не проверены: <b>{data['unknown']}</b>\n\n"
        f"<b>Языки Telegram</b>\n{languages}\n\n"
        "ℹ️ Telegram не передаёт пол и страну пользователя, поэтому эти разрезы не вычисляются.",
        reply_markup=_one_button("⬅️ К боту", f"bot:{bot.id}"),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("delete:"))
async def delete_prompt(callback: CallbackQuery, owner: Owner) -> None:
    message = _callback_message(callback)
    bot = await _get_owned(owner, (callback.data or "").split(":")[1])
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await owner_answer(
        message,
        f"🗑 Удалить @{bot.username}?\n\nНастройки и статистика будут удалены без восстановления.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    owner_button(
                        text="✅ Да, удалить",
                        callback_data=f"delete-confirm:{bot.id}",
                        style="danger",
                    ),
                    owner_button(text="❌ Нет", callback_data=f"bot:{bot.id}"),
                ]
            ]
        ),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("delete-confirm:"))
async def delete_confirm(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    message = _callback_message(callback)
    bot = await _get_owned(owner, (callback.data or "").split(":")[1])
    if bot is None:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    from .bot_deletion import request_bot_deletion

    async with session_factory() as session:
        await request_bot_deletion(session, bot.id, owner.id)
        await session.commit()
    await state.clear()
    await owner_answer(
        message,
        "Удаление выполняется. Можно продолжать работу с другими ботами.\n"
        "Сообщим, когда настройки и статистика будут удалены.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[_home_row()]),
    )
    await callback.answer()


@router.callback_query(F.data == "cancel")
async def cancel(callback: CallbackQuery, state: FSMContext) -> None:
    message = _callback_message(callback)
    await state.clear()
    await owner_answer(message, "Действие отменено.", reply_markup=await main_keyboard())
    await callback.answer()


def _subscription_amount(value: object) -> str:
    return format(Decimal(str(value)), ".2f").rstrip("0").rstrip(".").replace(".", ",")


def _checkout_offer_details(payment: Payment, *, method: str) -> str:
    snapshot = payment.purchase_snapshot or {}
    private = payment.offer == "private_weekly"
    amount = snapshot.get("amount", payment.amount_rub) if method == "crypto_pay" else payment.original_amount
    currency = str(snapshot.get("fiat", "RUB")) if method == "crypto_pay" else "XTR"
    symbol = {"RUB": "₽", "USD": "$", "XTR": "Stars"}.get(currency, currency)
    title = "Business+" if private else "Business"
    result = f"<b>{title} · {payment.period_days} дней</b>\nСтоимость: <b>{_subscription_amount(amount)} {html.escape(symbol)}</b>."
    discount = int(snapshot.get("discount_percent", BUSINESS_DISCOUNTS.get(payment.period_days // 30, 0))) if not private else 0
    if discount:
        result += f" Скидка {discount}% уже учтена."
    if private:
        return result + "\nВсе возможности Business. Менеджер настроит приветственного бота и приветственную цепочку — вам не нужно заниматься настройками.\n$15 за 7 дней. Продление оплачивается вручную. Напоминания можно отменить или возобновить в разделе «Подписка»."
    if method == "telegram_stars" and snapshot.get("recurring", payment.period_days == 30):
        return result + "\nАвтопродление каждые 30 дней. Отключить его можно в Telegram, в списке подписок Stars."
    result += "\nРазовая оплата, без автопродления."
    if payment.period_days > 30:
        result += " Прежнее автопродление Stars отключим после подтверждения оплаты."
    return result


@router.message(F.text == "💎 ПОДПИСКА")
async def subscription_menu(message: Message, owner: Owner) -> None:
    async with session_factory() as session:
        access = await access_for_owner(session, owner.id)
        plan = await session.scalar(select(Plan).where(Plan.slug == "business"))
        stars_enabled = await feature_flag_enabled(session, "telegram_stars_checkout")
        crypto_enabled = await feature_flag_enabled(session, "crypto_pay_bot_checkout")
        private_enabled = await private_manager(session)
        private = private_payload(await session.get(PrivateSubscription, owner.id))
        from .models import StarsRenewalCancellation
        cancel_status = await session.scalar(select(StarsRenewalCancellation.status).where(
            StarsRenewalCancellation.owner_id == owner.id, StarsRenewalCancellation.status != "sent"
        ).order_by(StarsRenewalCancellation.due_at.desc()).limit(1))
    rows: list[list[TelegramInlineKeyboardButton]] = []
    if plan is not None:
        for months in BUSINESS_DISCOUNTS:
            quote = business_quote(plan, months)
            period_rows = []
            label = f"{months} мес."
            if stars_enabled and payment_method_ready(plan, "telegram_stars"):
                period_rows.append(owner_button(text=f"{label} · {quote['xtr']} Stars", callback_data=f"pay:stars:{months}"))
            if crypto_enabled and payment_method_ready(plan, "crypto_pay"):
                period_rows.append(owner_button(text=f"{label} · {_subscription_amount(quote['rub'])} ₽", callback_data=f"pay:crypto:{months}"))

            if period_rows:
                rows.append(period_rows)
    if plan is not None and payment_method_ready(plan, "crypto_pay"):
        for months in BUSINESS_DISCOUNTS:
            rows.append([owner_button(text=f"{months} мес. · с баланса USDT", callback_data=f"wallet:quote:business:{months}")])
    rows.append([owner_button(text="Баланс · USDT и автопродление", callback_data="menu:wallet")])
    from .models import WalletRenewal
    async with session_factory() as session:
        wallet_renewals = list((await session.scalars(select(WalletRenewal).where(WalletRenewal.owner_id == owner.id))).all())
    for renewal in wallet_renewals:
        rows.append([owner_button(text=f"{renewal.offer} · автопродление {'Вкл.' if renewal.enabled else 'Выкл.'}", callback_data=f"wallet:renew:{renewal.offer}:{int(not renewal.enabled)}")])
    if private_enabled and crypto_enabled:
        rows.append([owner_button(text="Business+ · с баланса USDT", callback_data="wallet:quote:private_weekly:1")])
        rows.append([owner_button(text="Business+ · $15 / нед.", callback_data="pay:private")])
    if private:
        action = "cancel" if private["renewal_enabled"] else "resume"
        rows.append([owner_button(text="Отменить продление" if action == "cancel" else "Возобновить продление", callback_data=f"private:{action}")])
    ends_label = access.ends_at.astimezone(ZoneInfo("Europe/Minsk")).strftime("%d.%m.%Y %H:%M (Минск)") if access.ends_at else "без ограничения срока"
    status_text = (
        f"<b>Business</b> · до {ends_label}"
        if access.plan_slug == "business"
        else "Ваш тариф — <b>Free</b>."
    )
    if private:
        private_end = datetime.fromisoformat(str(private["ends_at"])).astimezone(ZoneInfo("Europe/Minsk")).strftime("%d.%m.%Y %H:%M (Минск)")
        status_text += f"\nBusiness+ оплачен до <b>{private_end}</b>. "
        status_text += "Напоминания включены." if private["renewal_enabled"] else "Продление отменено, оплаченный срок сохранён."
        if private["payment_check_pending"]:
            status_text += " Проверяем оплату."
    if cancel_status:
        status_text += "\nНе удалось отключить прежнее автопродление Stars. Проверьте его в Telegram." if cancel_status == "failed" else "\nОтключаем прежнее автопродление Stars. Оплаченный срок уже сохранён."
    await answer_with_ui_fallback(
        message,
        "💎 <b>Подписка</b>\n\n"
        f"{status_text}\n\n"
        + ("Выберите срок Business.\nStars — Telegram Stars · ₽ — Crypto Pay." if rows else "Оплата сейчас недоступна. Попробуйте позже.")
        + ("\n\nBusiness+ · $15 за 7 дней: все возможности Business и настройка приветственного бота и цепочки менеджером. Продление вручную." if private_enabled and crypto_enabled else ""),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[*rows, _home_row()]),
    )


@router.callback_query(F.data == "menu:subscription")
async def subscription_menu_callback(callback: CallbackQuery, owner: Owner) -> None:
    await subscription_menu(_callback_message(callback), owner)
    await callback.answer()


@router.callback_query((F.data == "pay:crypto") | F.data.startswith("pay:crypto:") | (F.data == "pay:private"))
async def pay_crypto(callback: CallbackQuery, owner: Owner) -> None:
    message = _callback_message(callback)
    offer = "private_weekly" if callback.data == "pay:private" else "business"
    raw_months = (callback.data or "").split(":")[-1]
    months = int(raw_months) if raw_months.isdigit() else 1
    if months not in BUSINESS_DISCOUNTS:
        await callback.answer("Неизвестный период", show_alert=True)
        return
    await callback.answer("Готовлю счёт в Crypto Pay…")
    await send_crypto_checkout(message, owner, months=months, offer=offer)


async def send_crypto_checkout(message: Message, owner: Owner, *, months: int, offer: str) -> None:
    settings = get_settings()
    try:
        async with independent_session() as session:
            payment = await create_crypto_checkout(
                session,
                owner.id,
                CryptoPayClient(settings.crypto_pay_api_token, settings.crypto_pay_api_base_url),
                surface="bot", months=months, offer=offer,
            )
    except (FinanceError, CryptoPayError) as exc:
        await owner_answer(
            message,
            "⚠️ <b>Сейчас не получилось создать счёт Crypto Pay</b>\n\n"
            f"{html.escape(str(exc))}\n\nПопробуйте ещё раз чуть позже — тариф и ваши настройки не изменились.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [owner_button(text="↩️ К способам оплаты", callback_data="menu:subscription")],
                    _home_row(),
                ]
            ),
        )
        return
    await owner_answer(
        message,
        "💎 <b>Счёт Crypto Pay</b>\n\n"
        f"<blockquote>{_checkout_offer_details(payment, method='crypto_pay')}</blockquote>\n\n"
        "Доступ обновится после подтверждения оплаты.\n"
        f"Счёт действует до <b>{payment.expires_at.astimezone(ZoneInfo('Europe/Minsk')):%H:%M} (Минск)</b>.",
        operation_key=f"payment:{payment.id}",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [owner_button(text="💎 Оплатить в Crypto Bot", url=payment.invoice_url)],
                [owner_button(text="↩️ К способам оплаты", callback_data="menu:subscription")],
            ]
        ),
    )


async def _create_owner_stars_invoice_link(payment: Payment, plan: Plan) -> str:
    if plan.price_xtr is None:
        raise FinanceError("Цена Stars не настроена")
    return await interface_bot().create_invoice_link(**stars_invoice_options(payment))


async def _fail_created_payment(payment_id: int) -> None:
    async with session_factory() as session:
        payment = await session.get(Payment, payment_id)
        if payment is not None and payment.status == "created":
            payment.status = "failed"
            await session.commit()


@router.callback_query((F.data == "pay:stars") | F.data.startswith("pay:stars:"))
async def pay_stars(callback: CallbackQuery, owner: Owner) -> None:
    message = _callback_message(callback)
    await callback.answer("Открываю оплату в Telegram Stars…")
    raw_months = (callback.data or "").split(":")[-1]
    months = int(raw_months) if raw_months.isdigit() else 1
    if months not in BUSINESS_DISCOUNTS:
        return
    payment_id: int | None = None
    try:
        async with independent_session() as session:
            payment = await create_stars_checkout(session, owner.id, surface="bot", months=months)
            payment_id = payment.id
            plan = await session.get(Plan, payment.plan_id)
            if plan is None:
                raise FinanceError("Тариф Business временно недоступен")
            invoice_url = payment.invoice_url
            if not invoice_url:
                await session.commit()
                invoice_url = await _create_owner_stars_invoice_link(payment, plan)
                payment.invoice_url = invoice_url
                payment.provider_payload = {"subscription_period": stars_invoice_options(payment).get("subscription_period"), "surface": "bot"}
                await session.commit()
    except (FinanceError, TelegramAPIError):
        if payment_id is not None:
            await _fail_created_payment(payment_id)
        logger.warning(
            "Stars invoice link creation failed owner_id=%s payment_id=%s",
            owner.id,
            payment_id,
            exc_info=True,
        )
        await owner_answer(
            message,
            "⚠️ <b>Telegram Stars пока не открыл счёт</b>\n\n"
            "Платёж не списан, а подписка и настройки остались без изменений. "
            "Попробуйте ещё раз через минуту или выберите Crypto Pay.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [owner_button(text="⭐ Попробовать ещё раз", callback_data="pay:stars")],
                    [owner_button(text="↩️ К способам оплаты", callback_data="menu:subscription")],
                ]
            ),
        )
        return
    await owner_answer(
        message,
        "⭐ <b>Счёт Telegram Stars</b>\n\n"
        f"<blockquote>{_checkout_offer_details(payment, method='telegram_stars')}</blockquote>\n\n"
        "Telegram покажет сумму перед подтверждением. Доступ обновится после оплаты.\n"
        f"Счёт действует до <b>{payment.expires_at.astimezone(ZoneInfo('Europe/Minsk')):%H:%M} (Минск)</b>.",
        operation_key=f"payment:{payment.id}",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [owner_button(text=f"Оплатить {_subscription_amount(payment.original_amount)} Stars", url=invoice_url)],
                [owner_button(text="↩️ К способам оплаты", callback_data="menu:subscription")],
            ]
        ),
    )


@router.callback_query(F.data.in_({"private:cancel", "private:resume"}))
async def private_renewal_callback(callback: CallbackQuery, owner: Owner) -> None:
    async with session_factory() as session:
        try:
            await set_private_renewal(session, owner.id, callback.data == "private:resume", source=f"bot-private:{callback.id}")
            await session.commit()
        except ValueError:
            await callback.answer("Подписка не найдена", show_alert=True)
            return
    await callback.answer("Настройка сохранена")
    await subscription_menu(_callback_message(callback), owner)


@router.pre_checkout_query()
async def approve_stars_checkout(query: PreCheckoutQuery) -> None:
    try:
        async with session_factory() as session:
            payment = await session.scalar(
                select(Payment).where(
                    Payment.checkout_token == uuid.UUID(query.invoice_payload),
                    Payment.provider == "telegram_stars",
                    Payment.status == "created",
                    Payment.expires_at > datetime.now(UTC),
                )
            )
        valid = payment is not None and payment.original_amount == query.total_amount and query.currency == "XTR"
        if valid and payment is not None:
            async with session_factory() as session:
                purchaser = await session.get(Owner, payment.owner_id)
            valid = purchaser is not None and purchaser.telegram_id == query.from_user.id
    except (ValueError, FinanceError):
        valid = False
    await query.answer(ok=valid, error_message=None if valid else "Счёт больше не действителен")


@router.message(F.successful_payment)
async def stars_paid(message: Message, owner: Owner) -> None:
    payment = message.successful_payment
    if payment is None:
        return
    try:
        async with session_factory() as session:
            await settle_stars_payment(
                session,
                payload=payment.invoice_payload,
                telegram_payment_charge_id=payment.telegram_payment_charge_id,
                stars=payment.total_amount,
                is_recurring=bool(payment.is_recurring),
            )
    except FinanceError:
        logger.exception("Stars payment reconciliation failed owner_id=%s", owner.id)
        from .private_subscriptions import queue_notice
        async with session_factory() as session:
            await queue_notice(session, owner_id=owner.id, key=f"stars-review:{payment.telegram_payment_charge_id}",
                title="Платёж на проверке", body="Платёж получен, но требует сверки. Его идентификатор сохранён. Повторно платить не нужно.",
                ui={"temporary": True, "emoji_key": "warning"})
            await session.commit()
        return
    # The settlement transaction queues the single durable financial receipt.
    return


@router.message(F.text == "🤝 Партнёрская программа")
async def referral_dashboard(message: Message, owner: Owner) -> None:
    settings = get_settings()
    async with session_factory() as session:
        code = await ensure_referral_code(session, owner.id)
        balance = await available_balance(session, owner.id)
    await owner_answer(
        message,
        "🤝 <b>Партнёрская программа</b>\n\n"
        "Ставка зависит от числа активных платных клиентов: 10% / 15% / 20%. "
        "Начисления идут 6 месяцев с первой оплаты реферала.\n\n"
        f"Баланс: <b>{balance} ₽</b>\n"
        f"Ваша ссылка:\nhttps://t.me/{settings.interface_bot_username}?start=ref_{code.code}\n\n"
        "Минимальная сумма вывода — 1 000 ₽. Управление заявками появится в Mini App.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[_home_row()]),
    )


@router.callback_query(F.data == "menu:referrals")
async def referral_dashboard_callback(callback: CallbackQuery, owner: Owner) -> None:
    await referral_dashboard(_callback_message(callback), owner)
    await callback.answer()


@router.message(F.text == "📈 Аналитика")
async def analytics_placeholder(message: Message) -> None:
    settings = get_settings()
    await owner_answer(
        message,
        "📈 <b>Аналитика GramlyHello</b>\n\n"
        "В Mini App собраны реальные вступления, доставки, ошибки и показатели ротации. "
        "Мы не дополняем статистику выдуманными данными, которых Telegram не передаёт.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    owner_button(
                        text="📊 Открыть аналитику",
                        web_app=WebAppInfo(url=settings.mini_app_url),
                        style="primary",
                        emoji_key="analytics",
                    )
                ],
                _home_row(),
            ]
        ),
    )


@router.callback_query(F.data == "menu:analytics")
async def analytics_placeholder_callback(callback: CallbackQuery) -> None:
    await analytics_placeholder(_callback_message(callback))
    await callback.answer()


@router.callback_query(F.data == "menu:home")
async def main_menu_callback(callback: CallbackQuery, owner: Owner) -> None:
    await show_main_menu(_callback_message(callback), owner)
    await callback.answer()


@router.callback_query(F.data == "menu:hide-view-offer")
async def hide_view_offer(callback: CallbackQuery, owner: Owner) -> None:
    async with session_factory() as session:
        activity = await session.scalar(select(OwnerServiceActivity).where(
            OwnerServiceActivity.owner_id == owner.id,
            OwnerServiceActivity.service == "hello",
        ))
        if activity:
            activity.cross_offer_hidden = True
            await session.commit()
    await show_main_menu(_callback_message(callback), owner)
    await callback.answer()


@router.message()
async def unmatched_owner_input(message: Message, owner: Owner, state: FSMContext) -> None:
    if await state.get_state():
        await owner_answer(
            message, "Не получилось распознать ввод. Следуйте подсказке текущего шага "
            "или нажмите «Назад». Ваши настройки не изменены.",
        )
    else:
        await owner_answer(
            message, "Выберите действие кнопками меню ниже. Чтобы вернуться в главное меню, "
            "отправьте /start.", reply_markup=await main_keyboard(),
        )


async def _safe_callback_ack(make_request: Any, bot: Bot, method: Any) -> Any:
    try:
        return await make_request(bot, method)
    except TelegramAPIError:
        if getattr(method, "__api_method__", "") != "answerCallbackQuery":
            raise
        # A spinner acknowledgement is not a business effect and must never
        # abort a committed/pending operation. The durable screen is the reply.
        return True


_bot: Bot | None = None
_dispatcher: Dispatcher | None = None


def interface_bot() -> Bot:
    global _bot
    if _bot is None:
        settings = get_settings()
        if not settings.interface_bot_token:
            raise RuntimeError("WELCOME_INTERFACE_BOT_TOKEN is not configured")
        _bot = Bot(
            settings.interface_bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
            session=AiohttpSession(timeout=15),
        )
        _bot.session.middleware(_safe_callback_ack)
    return _bot


def interface_dispatcher() -> Dispatcher:
    global _dispatcher
    if _dispatcher is None:
        settings = get_settings()
        from .owner_actions import TransactionalRedis
        storage = RedisStorage(
            TransactionalRedis(redis.from_url(  # type: ignore[arg-type,no-untyped-call]
                settings.valkey_url, decode_responses=False,
                socket_timeout=5, socket_connect_timeout=3,
            ))
        )
        dispatcher = Dispatcher(storage=storage)
        ui_middleware = OwnerUiMiddleware()
        dispatcher.message.outer_middleware(ui_middleware)
        dispatcher.callback_query.outer_middleware(ui_middleware)
        middleware = OwnerMiddleware()
        dispatcher.message.outer_middleware(middleware)
        dispatcher.callback_query.outer_middleware(middleware)
        dispatcher.pre_checkout_query.outer_middleware(middleware)
        from .wallet_bot import router as wallet_router
        dispatcher.include_router(wallet_router)
        from .scenario_bot import router as scenario_router
        dispatcher.include_router(scenario_router)
        from .setup_bot import router as setup_router
        dispatcher.include_router(setup_router)
        dispatcher.include_router(router)
        _dispatcher = dispatcher
    return _dispatcher


async def process_interface_update(payload: dict[str, Any]) -> None:
    if get_settings().separate_owner_worker:
        from .owner_actions import run_owner_action
        await run_owner_action(payload)
        return
    update = Update.model_validate(payload)
    dispatcher = interface_dispatcher()
    storage = dispatcher.storage
    if not isinstance(storage, RedisStorage):
        raise RuntimeError("Owner bot requires Redis FSM storage")
    user_id = 0
    for key in ("message", "callback_query", "pre_checkout_query", "chat_member"):
        event = payload.get(key)
        sender = event.get("from") if isinstance(event, dict) else None
        if isinstance(sender, dict):
            user_id = int(sender.get("id") or 0)
            break
    async with storage.redis.lock(
        f"welcome:owner-lock:{user_id or update.update_id}",
        timeout=60,
        blocking_timeout=60,
    ):
        try:
            await dispatcher.feed_update(interface_bot(), update)
        except TelegramAPIError:
            # Business mutations are committed before response messages. A
            # transient Telegram response failure must not replay a completed
            # mutation such as a delay increment or approval toggle.
            logger.warning("Owner bot response failed update_id=%s", update.update_id, exc_info=True)
