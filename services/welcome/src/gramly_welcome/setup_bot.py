"""Free owner/delegate request inbox; visual work uses the restricted Mini App editor."""

from __future__ import annotations

import html

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message, WebAppInfo
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import setup_requests as service
from .config import get_settings
from .db import session_factory
from .models import ContentSetupRequest, ManagedBot, Owner
from .owner_bot import _callback_message, owner_answer, owner_button
from .owner_repository import owned_bot
from .setup_access import OPEN_SETUP_STATUSES
from .setup_api import enabled, unit

router = Router(name="content-setup")


class SetupInput(StatesGroup):
    username = State()
    note = State()
    comment = State()


def keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [owner_button(text=label, callback_data=data) for label, data in row] for row in rows
        ]
    )


async def show_list(message: Message, owner: Owner, *, incoming: bool = False) -> None:
    async with session_factory() as session:
        query = select(ContentSetupRequest).where(
            (ContentSetupRequest.delegate_owner_id == owner.id)
            & (ContentSetupRequest.delegate_telegram_id == owner.telegram_id)
            if incoming
            else ContentSetupRequest.owner_id == owner.id
        )
        items = list(await session.scalars(query.order_by(ContentSetupRequest.id.desc()).limit(30)))
    rows = [[(f"#{item.id} · {service.STATUSES[item.status]}", f"setup:view:{item.id}")] for item in items]
    rows += [
        [("Новая заявка", "setup:new:0")],
        [("Исходящие" if incoming else "Входящие", "setup:out:0" if incoming else "setup:in:0")],
        [("Главное меню", "menu:home")],
    ]
    await owner_answer(
        message,
        "<b>Настройка приветок · " + ("Входящие" if incoming else "Исходящие") + "</b>\n\n"
        "Бесплатная помощь настройщика с приветствиями, прощаниями и сценариями. Каналы, токены, аудитория и деньги ему недоступны.\n\n"
        + ("Выберите заявку." if items else "Заявок пока нет."),
        reply_markup=keyboard(rows),
    )


async def show_detail(message: Message, owner: Owner, request_id: int, *, invite: str | None = None) -> None:
    from .setup_api import document

    async with session_factory() as session:
        item = await service.authorized(session, request_id, owner)
        data = await document(session, item, owner)
        is_owner, status, revision = item.owner_id == owner.id, item.status, item.status_revision
    rows = []
    if not is_owner and status == "sent":
        rows += [[("Принять в работу", f"setup:take:{request_id}:{revision}")]]
    if not is_owner and status == "accepted":
        rows += [[("Начать настройку", f"setup:start:{request_id}:{revision}")]]
    if not is_owner and status == "in_work":
        rows += [[("Сдать владельцу", f"setup:submit:{request_id}:{revision}")]]
    if is_owner and status == "sent" and not data["invite_claimed"]:
        rows += [[("Перевыпустить приглашение", f"setup:reissue:{request_id}:{revision}")]]
    if is_owner and status == "awaiting_owner":
        rows += [[("Вернуть на доработку", f"setup:return:{request_id}:{revision}")]]
    if status in OPEN_SETUP_STATUSES:
        rows += [
            [("Комментарий", f"setup:comment:{request_id}:{revision}")],
            [("Отменить заявку", f"setup:confirm-cancel:{request_id}:{revision}")],
        ]
    markup = keyboard(rows + [[("К заявкам", "setup:out:0" if is_owner else "setup:in:0")]])
    markup.inline_keyboard.insert(
        0,
        [
            owner_button(
                text="Редактор · история · сравнение",
                web_app=WebAppInfo(url=f"{get_settings().mini_app_url}?section=setup&request={request_id}"),
                style="primary",
            )
        ],
    )
    bot_names = ", ".join(data["bot_names"][:5])
    if len(data["bot_names"]) > 5:
        bot_names += f" · ещё {len(data['bot_names']) - 5} в Mini App"
    text = (
        f"<b>Настройка приветок #{request_id}</b>\n{html.escape(data['status_label'])} · пакет {data['package_revision']}\n"
        f"Боты: {html.escape(bot_names)}\nКлиент: {html.escape(data['owner_label'])}\nНастройщик: @{html.escape(data['delegate_username'])}\n\n{html.escape(data['note'])}\n\n"
        "Редактирование владельцем заморожено до закрытия заявки. Публикует весь пакет только владелец после сравнения."
    )
    if invite:
        text += f"\n\nПередайте настройщику одноразовую ссылку (7 дней):\nhttps://t.me/{get_settings().interface_bot_username.lstrip('@')}?start=setup_{invite}"
    for event in data["history"][-5:]:
        text += "\n\n" + html.escape(
            event["kind"] + (": " + event["comment"][:180] if event["comment"] else "")
        )
    await owner_answer(message, text, reply_markup=markup)


async def show_bot_picker(message: Message, owner: Owner, selected: list[int]) -> None:
    async with session_factory() as session:
        bots = list(
            await session.scalars(
                select(ManagedBot)
                .where(ManagedBot.owner_id == owner.id, ManagedBot.is_active.is_(True))
                .order_by(ManagedBot.id)
                .limit(100)
            )
        )
    await owner_answer(
        message,
        "<b>Выберите боты для одной заявки</b>\n"
        f"Выбрано: {len(selected)}. Отметьте ботов и нажмите «Продолжить».\n"
        "Содержимое выбранных ботов будет заморожено до закрытия заявки.",
        reply_markup=keyboard(
            [
                [
                    (
                        (("Выбран · " if bot.id in selected else "")
                         + (bot.display_name or bot.username or str(bot.id)))[:64],
                        f"setup:pick:{bot.id}",
                    )
                ]
                for bot in bots
            ]
            + (
                [[(f"Продолжить · {len(selected)}", "setup:username:0")]]
                if bots
                else [[("Подключить бота и продолжить", "setup:addbot:0")]]
            )
            + [[("Отмена", "setup:out:0")]]
        ),
    )


async def show_create_review(message: Message, owner: Owner, state: FSMContext, note: str) -> None:
    if len(note) > 2000:
        raise ValueError("Описание — до 2000 символов")
    await state.update_data(setup_note=note)
    data = await state.get_data()
    async with session_factory() as session:
        names = list(
            await session.scalars(
                select(ManagedBot.display_name).where(
                    ManagedBot.owner_id == owner.id, ManagedBot.id.in_(data.get("setup_bots", []))
                )
            )
        )
    await owner_answer(
        message,
        "<b>Проверьте заявку перед отправкой</b>\nБоты: "
        + html.escape(", ".join(names))
        + "\nНастройщик: @"
        + html.escape(str(data.get("setup_username", "")))
        + "\n\n"
        + html.escape(note),
        reply_markup=keyboard(
            [[("Отправить и заморозить содержимое", "setup:send:0")], [("Отмена", "setup:out:0")]]
        ),
    )


@router.callback_query(F.data.startswith("setup:"))
async def setup_action(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    message = _callback_message(callback)
    parts = (callback.data or "").split(":")
    invite: str | None = None
    try:
        action, request_id = parts[1], int(parts[2])
        if action not in {"cancel", "confirm-cancel", "out", "in", "view"}:
            enabled()
        if action in {"out", "in", "view", "new"}:
            await state.clear()
        if action in {"out", "in"}:
            await show_list(message, owner, incoming=action == "in")
        elif action == "view":
            await show_detail(message, owner, request_id)
        elif action == "new":
            await state.update_data(setup_bots=[])
            await show_bot_picker(message, owner, [])
        elif action == "addbot":
            from .owner_bot import add_bot

            await add_bot(callback, state)
            await state.update_data(setup_after_connect=True)
        elif action == "note-empty":
            if await state.get_state() != SetupInput.note.state:
                raise ValueError("Откройте создание заявки заново")
            await show_create_review(message, owner, state, "")
        elif action == "return-empty":
            async with session_factory() as session, unit(session):
                item = await service.authorized(session, request_id, owner, lock=True)
                await service.action(session, item, owner, "return", int(parts[3]))
            await state.clear()
            await show_detail(message, owner, request_id)
        elif action == "send":
            data = await state.get_data()
            async with session_factory() as session, unit(session):
                item, invite = await service.create_request(
                    session,
                    owner,
                    list(data.get("setup_bots", [])),
                    str(data.get("setup_username", "")),
                    str(data.get("setup_note", "")),
                )
                request_id = item.id
            await state.clear()
            await show_detail(message, owner, request_id, invite=invite)
        elif action == "pick":
            data = await state.get_data()
            selected = list(data.get("setup_bots", []))
            if request_id in selected:
                selected.remove(request_id)
            else:
                async with session_factory() as session:
                    if await owned_bot(session, owner.id, request_id) is None:
                        raise LookupError("Бот недоступен. Обновите список и выберите своего подключённого бота")
                selected.append(request_id)
            await state.update_data(setup_bots=selected)
            await show_bot_picker(message, owner, selected)
        elif action == "username":
            if not (await state.get_data()).get("setup_bots"):
                raise ValueError("Выберите хотя бы одного бота")
            await state.set_state(SetupInput.username)
            await owner_answer(
                message,
                "Отправьте @username настройщика. При принятии проверим его Telegram username и закрепим ID.",
                reply_markup=keyboard([[("Отмена", "setup:out:0")]]),
            )
        elif action in {"comment", "return"}:
            async with session_factory() as session:
                item = await service.authorized(session, request_id, owner)
                service.check_revision(item, int(parts[3]))
                if action == "return":
                    service.require_role(item, owner, "owner")
            await state.set_state(SetupInput.comment)
            await state.update_data(setup_id=request_id, setup_revision=int(parts[3]), setup_action=action)
            await owner_answer(
                message,
                "Напишите комментарий до 2000 символов.",
                reply_markup=keyboard(
                    (
                        [[("Вернуть без комментария", f"setup:return-empty:{request_id}:{int(parts[3])}")]]
                        if action == "return"
                        else []
                    )
                    + [[("Назад", f"setup:view:{request_id}")]]
                ),
            )
        elif action == "confirm-cancel":
            async with session_factory() as session:
                await service.authorized(session, request_id, owner)
            await owner_answer(
                message,
                "Отменить заявку? Доступ настройщика будет немедленно закрыт. Опубликованные сообщения останутся.",
                reply_markup=keyboard(
                    [
                        [("Да, отменить", f"setup:cancel:{request_id}:{int(parts[3])}")],
                        [("Назад", f"setup:view:{request_id}")],
                    ]
                ),
            )
        else:
            async with session_factory() as session, unit(session):
                item = await service.authorized(session, request_id, owner, lock=True)
                invite = await service.action(session, item, owner, action, int(parts[3]))
            await show_detail(message, owner, request_id, invite=invite)
        await callback.answer()
    except (ValueError, LookupError, PermissionError, IntegrityError, HTTPException) as exc:
        await callback.answer(
            "Заявка конфликтует с другой. Обновите данные"
            if isinstance(exc, IntegrityError)
            else str(exc.detail)
            if isinstance(exc, HTTPException)
            else str(exc),
            show_alert=True,
        )


@router.message(SetupInput.username, ~F.text.startswith("/"), ~F.successful_payment)
@router.message(SetupInput.note, ~F.text.startswith("/"), ~F.successful_payment)
@router.message(SetupInput.comment, ~F.text.startswith("/"), ~F.successful_payment)
async def setup_input(message: Message, owner: Owner, state: FSMContext) -> None:
    data = await state.get_data()
    invite: str | None = None
    try:
        if await state.get_state() == SetupInput.username.state:
            import re

            username = (message.text or "").strip().lstrip("@")
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_]{0,31}", username):
                raise ValueError("Укажите Telegram username: латиница, цифры и _")
            await state.update_data(setup_username=username)
            await state.set_state(SetupInput.note)
            await owner_answer(
                message,
                "Опишите задачу настройщику (до 2000 символов). После описания покажем заявку для подтверждения.",
                reply_markup=keyboard(
                    [[("Без описания", "setup:note-empty:0")], [("Отмена", "setup:out:0")]]
                ),
            )
            return
        if await state.get_state() == SetupInput.note.state:
            await show_create_review(message, owner, state, message.text or "")
            return
        async with session_factory() as session, unit(session):
            if await state.get_state() == SetupInput.comment.state:
                item = await service.authorized(session, int(data["setup_id"]), owner, lock=True)
                invite = await service.action(
                    session,
                    item,
                    owner,
                    str(data["setup_action"]),
                    int(data["setup_revision"]),
                    comment=message.text or "",
                )
            else:
                raise ValueError("Откройте заявку заново")
            request_id = item.id
        await state.clear()
        await show_detail(message, owner, request_id, invite=invite)
    except (ValueError, LookupError, PermissionError, IntegrityError, HTTPException) as exc:
        await owner_answer(
            message,
            html.escape(
                "Заявка уже существует. Откройте исходящие" if isinstance(exc, IntegrityError) else str(exc)
            ),
        )


async def accept_invite(message: Message, owner: Owner, token: str) -> None:
    try:
        enabled()
        client = message.bot
        if client is None:
            raise ValueError("Откройте приглашение в Telegram-боте")
        chat = await client.get_chat(owner.telegram_id, request_timeout=5)
        usernames = list(chat.active_usernames or [])
        if chat.username:
            usernames.append(chat.username)
        async with session_factory() as session, unit(session):
            item = await service.claim_invite(session, token, owner, usernames)
            request_id = item.id
        await show_detail(message, owner, request_id)
    except (TelegramAPIError, TimeoutError):
        await owner_answer(message, "Telegram не вернул ваш username. Повторно откройте приглашение позже")
    except (ValueError, LookupError, PermissionError, HTTPException) as exc:
        await owner_answer(
            message, html.escape(str(exc.detail) if isinstance(exc, HTTPException) else str(exc))
        )
