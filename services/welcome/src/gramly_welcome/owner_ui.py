"""One persistent control message, independent of the owner's business FSM.

The existing owner-update lock serializes these sessions across workers. Callback
tokens reference a particular rendered keyboard, so old buttons cannot replay a
mutation. Real Telegram previews are temporary, separately tracked messages.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from contextvars import ContextVar
from html.parser import HTMLParser
from pathlib import Path
from time import monotonic
from typing import Any, cast

from aiogram import BaseMiddleware, Bot
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    TelegramObject,
)
from redis.asyncio import Redis
from redis.exceptions import RedisError

from .bot_ui import (
    answer_with_ui_fallback,
    button_label,
    infer_emoji_key,
    inline_button,
    plain_markup,
    plain_reply_markup,
    plain_text,
    premium_text,
)
from .content_service import ContentSetupLocked
from .owner_actions import current_action, stage_screen

legal_command = Command("privacy", "terms")
START_INTRO_URL = "https://gramly.tech/static/learning/00-hello-intro-v1.mp4"
START_INTRO_PATH = Path("/app/assets/learning") / START_INTRO_URL.rsplit("/", 1)[-1]

logger = logging.getLogger(__name__)
_current: ContextVar[OwnerUiSession | None] = ContextVar("owner_ui", default=None)


async def cleanup_owner_inputs(bot: Bot, chat_id: int, message_ids: list[int]) -> list[int]:
    """Best-effort cleanup of already processed private input, with a bounded retry list."""
    remaining = []
    deadline = asyncio.get_running_loop().time() + 3
    for message_id in dict.fromkeys(message_ids):
        if asyncio.get_running_loop().time() >= deadline:
            remaining.append(message_id)
            continue
        try:
            async with asyncio.timeout(1):
                await bot.delete_message(chat_id, message_id, request_timeout=1)
        except TelegramBadRequest:
            # Already deleted (including tokens), or outside Telegram's deletion window.
            continue
        except Exception:
            remaining.append(message_id)
            logger.warning("Processed owner input cleanup deferred")
    return remaining


def _navigation(raw: str) -> bool:
    return (
        re.fullmatch(
            r"(?:menu:(?:home|bots|subscription|referrals|analytics|wallet)|help:[a-z_-]+|"
            r"(?:bots|bot|guide|requests|stats|show-wdelay|approval-delay|rotation|connect|connect-check|msg|farewell):\d+|"
            r"wallet:(?:topup|history:(?:all|topups|charges):\d+)|requests:\d+:\d+|approval-channel:\d+|toggle-approval:\d+|"
            r"chain:editor:\d+|chain:step:\d+:\d+|chain:assign:\d+(?::\d+)?)",
            raw,
        )
        is not None
    )


def _legacy_navigation(raw: str) -> bool:
    # Opening a draft/finishing onboarding has application side effects, so old
    # keyboards only get these read-only entry points. Current buttons are signed.
    return _navigation(raw) and not raw.startswith(("msg:", "farewell:", "guide:", "chain:"))


class _ScreenPages(HTMLParser):
    """Split rendered HTML without truncating copy or breaking open entities."""

    def __init__(self, budget: int) -> None:
        super().__init__(convert_charrefs=True)
        self.budget = budget
        self.units = 0
        self.parts: list[str] = []
        self.tags: list[tuple[str, str]] = []
        self.pages: list[str] = []

    def flush(self) -> None:
        if not self.units:
            return
        self.pages.append("".join(self.parts) + "".join(f"</{name}>" for name, _ in reversed(self.tags)))
        self.parts = [opening for _, opening in self.tags]
        self.units = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tg-emoji" and self.units > self.budget - 32:
            self.flush()
        opening = self.get_starttag_text() or f"<{tag}>"
        self.tags.append((tag, opening))
        self.parts.append(opening)

    def handle_endtag(self, tag: str) -> None:
        self.parts.append(f"</{tag}>")
        if self.tags and self.tags[-1][0] == tag:
            self.tags.pop()

    def handle_data(self, data: str) -> None:
        for character in data:
            units = len(character.encode("utf-16-le")) // 2
            if self.units + units > self.budget:
                self.flush()
            self.parts.append(html.escape(character, quote=False))
            self.units += units


def screen_pages(text: str) -> list[str]:
    parser = _ScreenPages(3500)
    parser.feed(text)
    parser.close()
    parser.flush()
    return parser.pages or [text]


def owner_screen_text(text: str) -> str:
    """Decorate product copy only; actual customer previews bypass this renderer."""
    if "<tg-emoji" in text:
        return text
    key = infer_emoji_key(text)
    if text.startswith(("Нет доступа", "Не удалось", "Ошибка", "Недостаточно", "Некоррект")):
        key = "warning"
    elif text.startswith(("Готово", "Сохранено", "Каналы подключены", "Оплата подтверждена")):
        key = "success"
    first, separator, rest = text.partition("\n")
    first = button_label(first)
    text = first + separator + rest
    if "<b>" not in first and "<blockquote" not in first:
        if len(first) <= 110:
            text = f"<b>{first}</b>" + (separator + rest if separator else "")
        else:
            text = "<b>Gramly Hello</b>\n\n" + text
    if "<blockquote" not in text:
        paragraphs = text.split("\n\n")
        for index in range(1, len(paragraphs)):
            visible = re.sub("<[^>]+>", "", paragraphs[index]).strip()
            if visible.startswith(("Введите", "Отправьте", "Выберите", "Важно:", "Чтобы ", "Бот должен", "Добавьте")):
                paragraphs[index] = f"<blockquote>{paragraphs[index]}</blockquote>"
        text = "\n\n".join(paragraphs)
    return premium_text(text, key)


class OwnerUiSession:
    def __init__(self, bot: Bot, redis: Any, chat_id: int, user_id: int) -> None:
        self.bot, self.redis, self.chat_id = bot, redis, chat_id
        self.key = f"welcome:owner-ui:{bot.id}:{chat_id}:{user_id}"
        self.data: dict[str, Any] = {}
        self.back_route = "menu:home"
        self.notices: list[str] = []
        self.replace_anchor: int | None = None

    async def load(self) -> None:
        raw = await self.redis.get(self.key)
        try:
            value = json.loads(raw) if raw else {}
            self.data = value if isinstance(value, dict) else {}
        except (ValueError, TypeError):
            self.data = {}
        # Old or partially written Redis UI state must never break /start.
        for key in ("actions",):
            if not isinstance(self.data.get(key, {}), dict):
                self.data.pop(key, None)
        for key in ("history", "pages", "preview_ids", "retired_preview_ids", "retired_control_ids", "input_ids", "picker_ids"):
            if not isinstance(self.data.get(key, []), list):
                self.data.pop(key, None)
        if not isinstance(self.data.get("message_id", 0), int):
            self.data.pop("message_id", None)
        if self.data.get("markup"):
            try:
                InlineKeyboardMarkup.model_validate(self.data["markup"])
            except ValueError:
                self.data.pop("markup", None)

    async def save(self) -> None:
        await self.redis.set(self.key, json.dumps(self.data), ex=90 * 86400)

    def navigate(self, route: str, *, back: bool = False) -> None:
        current = str(self.data.get("route") or "menu:home")
        history = list(self.data.get("history") or [])
        if route == "menu:home":
            history = []
        elif back or route in history:
            if route in history:
                history = history[: history.index(route)]
        elif _navigation(route) and route != current:
            history = [*history, current][-12:]
        self.back_route = (history[-1] if history else "menu:home") if _navigation(route) else current
        if _navigation(route):
            self.data.update(route=route, history=history)

    async def cleanup_preview(self, *, include_current: bool = True) -> None:
        remaining = []
        deadline = asyncio.get_running_loop().time() + 3
        retired = self.data.get("retired_control_ids", [])
        previews = [*self.data.get("retired_preview_ids", []),
                    *(self.data.get("preview_ids", []) if include_current else [])]
        for message_id in dict.fromkeys([*previews, *retired]):
            if not isinstance(message_id, int):
                continue
            if message_id == self.data.get("message_id"):
                continue
            if asyncio.get_running_loop().time() >= deadline:
                remaining.append(message_id)
                continue
            try:
                async with asyncio.timeout(1):
                    await self.bot.delete_message(self.chat_id, message_id)
            except TelegramBadRequest:
                # Already removed or Telegram's deletion window has elapsed.
                continue
            except Exception:
                remaining.append(message_id)
                logger.warning("Temporary owner preview cleanup deferred")
        if include_current:
            self.data["preview_ids"] = []
        self.data["retired_preview_ids"] = [item for item in remaining if item not in retired]
        self.data["retired_control_ids"] = [item for item in remaining if item in retired]
        await self.save()

    async def track_preview(self, message_ids: tuple[int, ...]) -> None:
        self.data["preview_ids"] = list(dict.fromkeys([*self.data.get("preview_ids", []), *message_ids]))
        await self.save()

    async def render(
        self, text: str, markup: InlineKeyboardMarkup | None, *,
        operation_key: str | None = None, video_menu: bool = False,
    ) -> None:
        if markup is None:
            self.notices.append(text)
            # Error/input feedback keeps the current actionable controls.
            raw_markup = self.data.get("markup")
            markup = InlineKeyboardMarkup.model_validate(raw_markup) if raw_markup else None
        elif self.notices:
            text = "\n\n".join([*self.notices, text])
            self.notices.clear()
        text = owner_screen_text(text)
        self.data["operation_key"] = operation_key
        rows = [list(row) for row in markup.inline_keyboard] if markup else []
        if not any(
            button.callback_data
            and (
                button.callback_data.startswith("$back:")
                or any(
                    word in button.text.lower()
                    for word in ("назад", "отмена", "к боту", "к цепоч", "к списку")
                )
            )
            for row in rows
            for button in row
        ):
            rows.append([inline_button("Назад", callback_data=f"$back:{self.back_route}", emoji_key="back")])
        raw_markup = InlineKeyboardMarkup(inline_keyboard=rows)
        self.data.update(pages=screen_pages(text), markup=raw_markup.model_dump(exclude_none=True))
        await self.display_page(0, video_menu=video_menu)

    async def display_page(self, index: int, *, video_menu: bool = False) -> None:
        pages = list(self.data.get("pages") or ["Откройте меню командой /start."])
        index = max(0, min(index, len(pages) - 1))
        text = pages[index]
        if "<tg-emoji" not in text:
            title = re.search(r"<b>(.*?)</b>", pages[0])
            text = owner_screen_text(f"<b>{title.group(1) if title else 'Gramly Hello'}</b>\n\n{text}" if index else text)
        raw_markup = InlineKeyboardMarkup.model_validate(self.data.get("markup") or {"inline_keyboard": []})
        rows = [list(row) for row in raw_markup.inline_keyboard]
        if len(pages) > 1:
            controls = []
            if index:
                controls.append(
                    inline_button(
                        "Предыдущая страница", callback_data=f"owner-ui-page:{index - 1}", emoji_key="back"
                    )
                )
            if index + 1 < len(pages):
                controls.append(
                    inline_button(
                        "Следующая страница", callback_data=f"owner-ui-page:{index + 1}", emoji_key="next"
                    )
                )
            rows.insert(0, controls)
            text += f"\n\n<i>Страница {index + 1} из {len(pages)}</i>"
        revision = uuid.uuid4().hex[:12]
        actions: dict[str, str] = {}
        encoded_rows = []
        for row in rows:
            encoded = []
            for button in row:
                # Old UI sessions can contain labels generated before this release.
                button = button.model_copy(update={
                    "text": button_label(button.text),
                    "icon_custom_emoji_id": button.icon_custom_emoji_id or inline_button(
                        button.text, callback_data=button.callback_data, url=button.url,
                    ).icon_custom_emoji_id,
                })
                if button.callback_data:
                    token = f"ui:{revision}:{len(actions)}"
                    actions[token] = button.callback_data
                    button = button.model_copy(update={"callback_data": token})
                encoded.append(button)
            encoded_rows.append(encoded)
        encoded_markup = InlineKeyboardMarkup(inline_keyboard=encoded_rows)
        anchor = self.data.get("message_id")
        replace_anchor = self.replace_anchor
        if video_menu or self.data.get("video_menu"):
            replace_anchor = anchor
        if replace_anchor is not None:
            anchor = None
        if stage_screen({"chat_id": self.chat_id, "anchor": anchor, "text": text,
                         "replace_anchor": replace_anchor, "video_menu": video_menu,
                         "markup": encoded_markup.model_dump(mode="json", exclude_none=True),
                         "storage_key": self.key}):
            self.data.update(actions=actions, page=index)
            await self.save()
            return
        video_id = await send_start_intro(self.bot, self.chat_id, encoded_markup, cache=self.redis) if video_menu else None
        try:
            if anchor:
                await self._edit(anchor, text, encoded_markup)
            else:
                anchor = video_id or await self._send(text, encoded_markup)
        except TelegramBadRequest as exc:
            error = str(exc).lower()
            if not anchor or not any(
                reason in error
                for reason in (
                    "message to edit not found",
                    "message can't be edited",
                    "there is no text in the message",
                )
            ):
                raise
            anchor = await self._send(text, encoded_markup)
        self.data.update(message_id=anchor, actions=actions, page=index, video_menu=video_id is not None)
        if replace_anchor is not None:
            self.data["retired_control_ids"] = [*self.data.get("retired_control_ids", []), replace_anchor]
            self.replace_anchor = None
        await self.save()
        if self.data.get("remove_keyboard"):
            notice = owner_screen_text("Выбор канала закрыт.")
            try:
                closed = await self.bot.send_message(self.chat_id, notice, reply_markup=ReplyKeyboardRemove())
            except TelegramBadRequest:
                closed = await self.bot.send_message(self.chat_id, plain_text(notice), reply_markup=ReplyKeyboardRemove())
            self.data["retired_control_ids"] = [*self.data.get("retired_control_ids", []), closed.message_id]
            self.data.pop("remove_keyboard", None)
            await self.save()
        if self.data.get("retired_control_ids"):
            await self.cleanup_preview(include_current=False)

    async def _send(self, text: str, markup: InlineKeyboardMarkup) -> int:
        try:
            message = await self.bot.send_message(self.chat_id, text, reply_markup=markup)
        except TelegramBadRequest:
            message = await self.bot.send_message(
                self.chat_id, plain_text(text), reply_markup=plain_markup(markup)
            )
        return message.message_id

    async def _edit(self, anchor: int, text: str, markup: InlineKeyboardMarkup) -> None:
        try:
            await self.bot.edit_message_text(
                text, chat_id=self.chat_id, message_id=anchor, reply_markup=markup
            )
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            await self.bot.edit_message_text(
                plain_text(text),
                chat_id=self.chat_id,
                message_id=anchor,
                reply_markup=plain_markup(markup),
            )


async def render_owner_ui(
    message: Message, text: str, *, reply_markup: InlineKeyboardMarkup | None = None,
    operation_key: str | None = None, video_menu: bool = False,
) -> None:
    current = _current.get()
    if current is None:
        # Payment receipts are notifications, not navigation. Persist their
        # send intent too, without replacing the current control anchor.
        markup = reply_markup or InlineKeyboardMarkup(inline_keyboard=[])
        if not stage_screen({"notification": True, "chat_id": message.chat.id, "anchor": None, "video_menu": video_menu,
                             "text": owner_screen_text(text), "markup": markup.model_dump(mode="json", exclude_none=True)}):
            if video_menu and message.bot is not None and await send_start_intro(message.bot, message.chat.id, markup):
                return
            await answer_with_ui_fallback(message, owner_screen_text(text), reply_markup=reply_markup)
    else:
        await current.render(text, reply_markup, operation_key=operation_key, video_menu=video_menu)


async def track_preview(message_ids: tuple[int, ...]) -> None:
    current = _current.get()
    if current is not None:
        await current.track_preview(message_ids)


async def send_start_intro(
    bot: Bot, chat_id: int, markup: InlineKeyboardMarkup, *, cache: Redis | None = None,
) -> int | None:
    started_at = monotonic()
    video_markup = InlineKeyboardMarkup(inline_keyboard=[
        row for row in markup.inline_keyboard if not (len(row) == 1 and row[0].url == START_INTRO_URL)
    ])
    cache_key = f"welcome:owner-start-video:{bot.id}:{START_INTRO_PATH.name}" if cache is not None else ""
    file_id: str | None = None
    if cache is not None:
        with suppress(RedisError, TimeoutError, UnicodeError):
            async with asyncio.timeout(0.2):
                cached = await cache.get(cache_key)
                file_id = cached.decode("utf-8") if isinstance(cached, bytes) else cached
    try:
        sent = None
        if file_id:
            try:
                sent = await bot.send_video(
                    chat_id, file_id, reply_markup=video_markup, supports_streaming=True, request_timeout=12,
                )
            except TelegramBadRequest as exc:
                reason = str(exc).lower()
                if not any(marker in reason for marker in (
                    "wrong file identifier", "wrong remote file identifier", "invalid file id", "file reference",
                )):
                    raise
                file_id = None
        if sent is None:
            sent = await bot.send_video(
                chat_id, FSInputFile(START_INTRO_PATH), reply_markup=video_markup,
                supports_streaming=True, request_timeout=12,
            )
    except (TelegramBadRequest, FileNotFoundError, PermissionError) as exc:
        logger.warning("Could not send owner start video (%s)", type(exc).__name__)
        return None
    except (TelegramAPIError, OSError) as exc:
        logger.warning("Could not send owner start video (%s)", type(exc).__name__)
        raise
    logger.info("Owner start video delivered via=%s duration_ms=%d",
                "file_id" if file_id else "upload", round((monotonic() - started_at) * 1000))
    if cache is not None and not file_id and sent.video is not None:
        with suppress(RedisError, TimeoutError):
            async with asyncio.timeout(0.2):
                await cache.set(cache_key, sent.video.file_id, ex=90 * 86400)
    return sent.message_id


async def answer_with_reply_keyboard(message: Message, text: str, markup: ReplyKeyboardMarkup) -> None:
    # Telegram chat selection needs a new message; edits only support inline keyboards.
    current = _current.get()
    if not stage_screen({"notification": True, "chat_id": message.chat.id, "anchor": None,
                         "text": owner_screen_text(text), "markup": markup.model_dump(mode="json", exclude_none=True),
                         "picker": True, "storage_key": current.key if current else None}):
        try:
            sent = await message.answer(owner_screen_text(text), reply_markup=markup)
        except TelegramBadRequest:
            sent = await message.answer(plain_text(owner_screen_text(text)), reply_markup=plain_reply_markup(markup))
        current = _current.get()
        if current is not None:
            current.data["picker_ids"] = list(dict.fromkeys([*current.data.get("picker_ids", []), sent.message_id]))
            await current.save()


async def show_owner_ui_page(index: int) -> None:
    current = _current.get()
    if current is not None:
        await current.display_page(index)


class OwnerUiMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if (
            isinstance(event, Message) and event.text and event.text.startswith(("/privacy", "/terms"))
            and await legal_command(event, data["bot"])
        ):
            data["owner_public_document"] = True
            return await handler(event, data)
        if not isinstance(event, (Message, CallbackQuery)) or (
            isinstance(event, Message) and event.successful_payment
        ):
            return await handler(event, data)
        message = event if isinstance(event, Message) else event.message
        if not isinstance(message, Message) or event.from_user is None:
            return await handler(event, data)
        session = OwnerUiSession(
            cast(Bot, data["bot"]), data["state"].storage.redis, message.chat.id, event.from_user.id
        )
        await session.load()
        if isinstance(event, CallbackQuery):
            raw = event.data or ""
            decoded = session.data.get("actions", {}).get(raw)
            if decoded is not None and session.data.get("message_id") == message.message_id:
                # Persist consumption before business code. If its commit succeeds
                # but Telegram's response fails, replay cannot toggle/pay twice.
                session.data["actions"].pop(raw, None)
                back = decoded.startswith("$back:")
                decoded = decoded.removeprefix("$back:")
                session.navigate(decoded, back=back)
                data["owner_ui_leave_form"] = back or _navigation(decoded)
                event = event.model_copy(update={"data": decoded})
            elif _legacy_navigation(raw):
                # Old notifications/legacy menus can navigate, never mutate.
                session.navigate(raw)
                data["owner_ui_leave_form"] = True
            else:
                await event.answer("Этот экран устарел. Откройте актуальное меню командой /start.")
                return None
        else:
            words = (event.text or "").split(maxsplit=1)
            command = words[0] if words else ""
            command = command.split("@", 1)[0]
            # Explicit /start must be visible at the bottom of the chat.
            # Keep the old anchor until Telegram confirms the replacement.
            if command == "/start":
                session.replace_anchor = session.data.get("message_id")
            route = {
                "/start": "menu:home",
                "/help": "help:home",
                "🤖 Мои Боты": "menu:bots",
                "💳 Подписка": "menu:subscription",
                "💎 ПОДПИСКА": "menu:subscription",
                "🤝 Партнёрская программа": "menu:referrals",
                "📈 Аналитика": "menu:analytics",
            }.get(command if command.startswith("/") else (event.text or ""), "input")
            session.navigate(route)
            data["owner_ui_leave_form"] = route != "input"
        leaving_picker = isinstance(event, CallbackQuery) and not (event.data or "").startswith(
            ("connect:", "connect-check:", "connect-more:")
        ) or isinstance(event, Message) and (event.text or "").startswith(("/start", "/help"))
        if leaving_picker and session.data.get("picker_ids"):
            session.data["remove_keyboard"] = True
            session.data["retired_control_ids"] = list(dict.fromkeys([
                *session.data.get("retired_control_ids", []), *session.data.pop("picker_ids", []),
            ]))
        # Only a new accepted user action retires the preceding preview.
        session.data["retired_preview_ids"] = list(dict.fromkeys([
            *session.data.get("retired_preview_ids", []), *session.data.get("preview_ids", []),
        ]))
        session.data["preview_ids"] = []
        await session.save()
        if current_action.get() is None:
            if not session.data.get("remove_keyboard"):
                await session.cleanup_preview(include_current=False)
            pending_inputs = [
                item for item in session.data.get("input_ids", [])
                if isinstance(item, int) and item != session.data.get("message_id")
            ]
            if pending_inputs:
                session.data["input_ids"] = await cleanup_owner_inputs(session.bot, message.chat.id, pending_inputs)
                await session.save()
        token = _current.set(session)
        try:
            try:
                result = await handler(event, data)
            except ContentSetupLocked as exc:
                await session.render(html.escape(str(exc)), None)
                if isinstance(event, CallbackQuery):
                    await event.answer()
                result = None
            if (
                isinstance(event, Message)
                and event.chat.type == "private"
                and event.from_user is not None
                and not event.from_user.is_bot
                and result is not UNHANDLED
            ):
                session.data["input_ids"] = list(dict.fromkeys([
                    *session.data.get("input_ids", []), event.message_id,
                ]))
                await session.save()
                # Production actions persist FSM, content and this cleanup intent
                # together. The reply worker deletes only after that commit.
                if current_action.get() is None:
                    session.data["input_ids"] = await cleanup_owner_inputs(
                        session.bot, message.chat.id, session.data["input_ids"],
                    )
                    await session.save()
            return result
        finally:
            _current.reset(token)
