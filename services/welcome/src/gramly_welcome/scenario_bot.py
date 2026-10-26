"""Native Telegram controls for the same scenarios used by the Mini App."""

from __future__ import annotations

import html

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .content_service import ContentValidationError, DraftConflictError, open_draft
from .db import session_factory
from .delays import DelayParseError, format_delay_clock, parse_delay
from .models import Channel, ContentFlow, FlowScenario, ManagedBot, Owner
from .owner_bot import owner_button
from .scenario_service import TRIGGERS, create_scenario, owned_scenario, require_enabled, update_scenario

router = Router(name="scenarios")


class ScenarioInput(StatesGroup):
    delay = State()
    name = State()


def keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [owner_button(text=label, callback_data=data) for label, data in row] for row in rows
        ]
    )


async def show_list(message: Message, owner: Owner, bot_id: int) -> None:
    from .owner_bot import owner_answer

    require_enabled()
    async with session_factory() as session:
        bot = await session.scalar(
            select(ManagedBot).where(
                ManagedBot.id == bot_id, ManagedBot.owner_id == owner.id, ManagedBot.is_active.is_(True)
            )
        )
        if bot is None:
            raise ContentValidationError("Бот недоступен")
        items = list(
            await session.scalars(
                select(FlowScenario)
                .join(ContentFlow)
                .where(FlowScenario.bot_id == bot_id, ContentFlow.is_active.is_(True))
                .order_by(FlowScenario.id)
            )
        )
        names = {
            flow.id: flow.name
            for flow in await session.scalars(
                select(ContentFlow).where(ContentFlow.bot_id == bot_id, ContentFlow.kind == "scenario")
            )
        }
    rows = [
        [(("● " if item.enabled else "○ ") + names[item.flow_id], f"scenario:view:{item.id}")]
        for item in items
    ]
    rows += [[("Создать сценарий", f"scenario:new:{bot_id}")], [("К боту", f"bot:{bot_id}")]]
    await owner_answer(
        message,
        "<b>Сценарии</b>\n\nНовые события переключают цепочку. Отправленные сообщения остаются. "
        "Работают только для пользователей, которые уже запустили этого бота.",
        reply_markup=keyboard(rows),
    )


async def show_detail(message: Message, owner: Owner, item_id: int) -> None:
    from .owner_bot import owner_answer

    async with session_factory() as session:
        item = await owned_scenario(session, owner.id, item_id)
        flow = await session.get(ContentFlow, item.flow_id)
        assert flow is not None
        version = await open_draft(session, owner.id, flow.id, owner.telegram_id)
        channel = await session.get(Channel, item.channel_id) if item.channel_id is not None else None
        rev = item.revision
    rows = [
        [("Редактор сообщений", f"chain:editor:{version.id}")],
        [("Название", f"scenario:name:{item.id}:{rev}")],
        [
            (
                "Приостановить" if item.enabled else "Включить / проверить права",
                f"scenario:enabled:{item.id}:{rev}",
            )
        ],
    ]
    if item.trigger in {"joined", "join_request"}:
        rows += [[("Канал сценария", f"scenario:channel:{item.id}:{rev}")]]
    if item.trigger == "idle":
        rows += [
            [("Изменить интервал", f"scenario:delay:{item.id}:{rev}")],
            [("Повтор: " + ("вкл" if item.repeat else "выкл"), f"scenario:repeat:{item.id}:{rev}")],
            [
                (
                    "После подписки: " + ("продолжать" if item.continue_after_subscription else "пауза"),
                    f"scenario:continue:{item.id}:{rev}",
                )
            ],
        ]
    rows += [
        [("Удалить сценарий", f"scenario:remove:{item.id}:{rev}")],
        [("К сценариям", f"scenario:list:{item.bot_id}")],
    ]
    description = "\nКанал: " + html.escape(channel.title) if channel else ""
    if item.trigger == "idle":
        description += "\nИнтервал: " + format_delay_clock(item.idle_seconds)
    if item.availability_error:
        description += "\n⚠️ " + html.escape(item.availability_error)
    await owner_answer(
        message,
        f"<b>{html.escape(flow.name)}</b>\n{TRIGGERS[item.trigger]}{description}\n\n"
        "Сначала сохраните и опубликуйте сообщения. Включение проверяет права Telegram.",
        reply_markup=keyboard(rows),
    )


@router.callback_query(F.data.startswith("scenario:"))
async def scenario_action(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    from .owner_bot import _callback_message, owner_answer

    message = _callback_message(callback)
    parts = (callback.data or "").split(":")
    try:
        require_enabled()
        action, resource = parts[1], int(parts[2])
        await state.clear()
        if action == "list":
            await show_list(message, owner, resource)
        elif action == "view":
            await show_detail(message, owner, resource)
        elif action == "new":
            await owner_answer(
                message,
                "<b>Какое событие запускает цепочку?</b>",
                reply_markup=keyboard(
                    [
                        [(label, f"scenario:choose:{resource}:{trigger}")]
                        for trigger, label in TRIGGERS.items()
                    ]
                    + [[("Назад", f"scenario:list:{resource}")]]
                ),
            )
        elif action in {"choose", "create"}:
            trigger = parts[3]
            if trigger not in TRIGGERS:
                raise ContentValidationError("Неизвестный триггер")
            if trigger in {"joined", "join_request"} and action == "choose":
                async with session_factory() as session:
                    channels = list(
                        await session.scalars(
                            select(Channel)
                            .join(ManagedBot)
                            .where(
                                Channel.bot_id == resource,
                                ManagedBot.owner_id == owner.id,
                                Channel.is_active.is_(True),
                                Channel.connection_enabled.is_(True),
                            )
                        )
                    )
                await owner_answer(
                    message,
                    "Выберите подключённый канал для события.",
                    reply_markup=keyboard(
                        [
                            [(channel.title, f"scenario:create:{resource}:{trigger}:{channel.id}")]
                            for channel in channels
                        ]
                        + [[("Назад", f"scenario:list:{resource}")]]
                    ),
                )
            else:
                async with session_factory() as session:
                    item = await create_scenario(
                        session,
                        owner_id=owner.id,
                        bot_id=resource,
                        author_id=owner.telegram_id,
                        name=TRIGGERS[trigger],
                        trigger=trigger,
                        channel_id=int(parts[4]) if len(parts) == 5 else None,
                    )
                    await session.commit()
                await show_detail(message, owner, item.id)
        else:
            revision = int(parts[3])
            async with session_factory() as session:
                item = await owned_scenario(session, owner.id, resource, lock=True)
                if item.revision != revision:
                    raise DraftConflictError("Настройки изменены. Откройте сценарий заново")
                if action in {"name", "delay"}:
                    await state.set_state(ScenarioInput.delay if action == "delay" else ScenarioInput.name)
                    await state.set_data({"scenario_id": item.id, "scenario_revision": revision})
                    await owner_answer(
                        message,
                        "Введите интервал ДД:ЧЧ:ММ:СС от 1 минуты до 180 дней. Например, 01:00 — одна минута."
                        if action == "delay"
                        else "Введите название, до 128 символов.",
                        reply_markup=keyboard([[("Отмена", f"scenario:view:{item.id}")]]),
                    )
                elif action == "channel":
                    channels = list(
                        await session.scalars(
                            select(Channel).where(
                                Channel.bot_id == item.bot_id,
                                Channel.is_active.is_(True),
                                Channel.connection_enabled.is_(True),
                            )
                        )
                    )
                    await owner_answer(
                        message,
                        "Выберите подключённый канал.",
                        reply_markup=keyboard(
                            [
                                [(channel.title, f"scenario:set-channel:{item.id}:{revision}:{channel.id}")]
                                for channel in channels
                            ]
                            + [[("Назад", f"scenario:view:{item.id}")]]
                        ),
                    )
                elif action == "set-channel":
                    await update_scenario(session, owner.id, item.id, revision, {"channel_id": int(parts[4])})
                    await session.commit()
                    await show_detail(message, owner, item.id)
                elif action == "remove":
                    await owner_answer(
                        message,
                        "Удалить сценарий? Следующие сообщения и повторы прекратятся. Уже отправленные сообщения сохранятся.",
                        reply_markup=keyboard(
                            [
                                [("Удалить", f"scenario:delete:{item.id}:{revision}")],
                                [("Отмена", f"scenario:view:{item.id}")],
                            ]
                        ),
                    )
                elif action == "delete":
                    flow = await session.get(ContentFlow, item.flow_id)
                    assert flow is not None
                    flow.is_active = False
                    bot_id = item.bot_id
                    await session.delete(item)
                    await session.commit()
                    await show_list(message, owner, bot_id)
                elif action in {"enabled", "repeat", "continue"}:
                    field = "continue_after_subscription" if action == "continue" else action
                    await update_scenario(
                        session, owner.id, item.id, revision, {field: not getattr(item, field)}
                    )
                    await session.commit()
                    await show_detail(message, owner, item.id)
                else:
                    raise ContentValidationError("Неизвестное действие")
        await callback.answer()
    except (ContentValidationError, LookupError, IntegrityError, ValueError) as exc:
        await callback.answer(
            "Для этого события уже есть сценарий" if isinstance(exc, IntegrityError) else str(exc),
            show_alert=True,
        )


@router.message(ScenarioInput.delay, ~F.text.startswith("/"), ~F.successful_payment)
@router.message(ScenarioInput.name, ~F.text.startswith("/"), ~F.successful_payment)
async def scenario_input(message: Message, owner: Owner, state: FSMContext) -> None:
    from .owner_bot import owner_answer

    data = await state.get_data()
    try:
        if await state.get_state() == ScenarioInput.delay.state:
            values: dict[str, int | str] = {"idle_seconds": parse_delay(message.text or "")}
        else:
            values = {"name": message.text or ""}
            if not str(values["name"]).strip():
                raise ContentValidationError("Название не может быть пустым")
        async with session_factory() as session:
            item = await update_scenario(
                session, owner.id, int(data["scenario_id"]), int(data["scenario_revision"]), values
            )
            await session.commit()
    except (ContentValidationError, DelayParseError, LookupError) as exc:
        await owner_answer(message, html.escape(str(exc)))
        return
    await state.clear()
    await show_detail(message, owner, item.id)
