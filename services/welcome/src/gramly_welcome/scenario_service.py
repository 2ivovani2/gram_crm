"""Owned scenario configuration shared by Telegram and the Mini App."""

from __future__ import annotations

from typing import Any

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramAPIError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .content_service import ContentValidationError, DraftConflictError, lock_content_bot
from .crypto import TokenDecryptionError, TokenKeyring
from .delays import MAX_DELAY_SECONDS
from .models import Channel, ContentFlow, ContentFlowVersion, ContentStep, FlowScenario, ManagedBot

TRIGGERS = {
    "idle": "Бездействие",
    "join_request": "Заявка в канал",
    "joined": "Вступление в канал",
    "text": "Текстовое сообщение",
}


def require_enabled() -> None:
    if not get_settings().flow_scenarios_enabled:
        raise ContentValidationError("Сценарии пока недоступны")


async def owned_scenario(
    session: AsyncSession, owner_id: int, scenario_id: int, *, lock: bool = False
) -> FlowScenario:
    query = (
        select(FlowScenario)
        .join(ManagedBot, ManagedBot.id == FlowScenario.bot_id)
        .where(
            FlowScenario.id == scenario_id, ManagedBot.owner_id == owner_id, ManagedBot.is_active.is_(True)
        )
    )
    scenario = await session.scalar(query)
    if scenario is None:
        raise LookupError("Сценарий не найден")
    if lock:
        await lock_content_bot(session, owner_id, bot_id=scenario.bot_id)
        scenario = await session.scalar(
            query.with_for_update(of=FlowScenario).execution_options(populate_existing=True)
        )
        if scenario is None:
            raise LookupError("Сценарий не найден")
    return scenario


async def validate_channel(
    session: AsyncSession, bot_id: int, trigger: str, channel_id: int | None
) -> int | None:
    if trigger not in TRIGGERS:
        raise ContentValidationError("Выберите доступный триггер")
    if trigger in {"idle", "text"}:
        if channel_id is not None:
            raise ContentValidationError("Для этого триггера канал не выбирается")
        return None
    channel = await session.scalar(
        select(Channel).where(
            Channel.id == channel_id,
            Channel.bot_id == bot_id,
            Channel.is_active.is_(True),
            Channel.connection_enabled.is_(True),
        )
    )
    if channel is None:
        raise ContentValidationError("Выберите подключённый канал этого бота")
    return channel.id


async def create_scenario(
    session: AsyncSession,
    *,
    owner_id: int,
    bot_id: int,
    author_id: int,
    name: str,
    trigger: str,
    channel_id: int | None = None,
    idle_seconds: int = 3600,
    repeat: bool = True,
    continue_after_subscription: bool = False,
) -> FlowScenario:
    require_enabled()
    await lock_content_bot(session, owner_id, bot_id=bot_id)
    channel_id = await validate_channel(session, bot_id, trigger, channel_id)
    if not name.strip() or len(name.strip()) > 128 or not 60 <= idle_seconds <= MAX_DELAY_SECONDS:
        raise ContentValidationError("Укажите название до 128 символов и интервал от 1 минуты до 180 дней")
    flow = ContentFlow(bot_id=bot_id, name=name.strip(), kind="scenario", assignment_mode="selected")
    session.add(flow)
    await session.flush()
    version = ContentFlowVersion(flow_id=flow.id, version=1, status="draft", author_telegram_id=author_id)
    session.add(version)
    await session.flush()
    session.add(
        ContentStep(
            version_id=version.id,
            position=0,
            payload={"type": "text", "text": "", "entities": []},
            delay_after_seconds=0,
        )
    )
    scenario = FlowScenario(
        bot_id=bot_id,
        flow_id=flow.id,
        trigger=trigger,
        channel_id=channel_id,
        enabled=False,
        idle_seconds=idle_seconds,
        repeat=repeat,
        continue_after_subscription=continue_after_subscription,
    )
    session.add(scenario)
    await session.flush()
    return scenario


async def rights_error(session: AsyncSession, scenario: FlowScenario) -> str:
    channel = await session.get(Channel, scenario.channel_id) if scenario.channel_id is not None else None
    bot = await session.get(ManagedBot, scenario.bot_id)
    if bot is None or not bot.is_active:
        return "Бот не подключён"
    if scenario.trigger in {"joined", "join_request"} and (
        channel is None
        or channel.bot_id != scenario.bot_id
        or not channel.connection_enabled
        or not channel.is_active
    ):
        return "Канал не подключён"
    try:
        token = TokenKeyring.parse(get_settings().token_encryption_keys).decrypt(bot.token_ciphertext)
        async with Bot(token, session=AiohttpSession(timeout=5)) as client:
            webhook = await client.get_webhook_info()
            member = (
                await client.get_chat_member(channel.telegram_id, bot.telegram_id)
                if channel is not None
                else None
            )
        if not webhook.url:
            return "Обновите подключение бота: webhook не настроен"
        update = {"joined": "chat_member", "join_request": "chat_join_request"}.get(
            scenario.trigger, "message"
        )
        allowed = webhook.allowed_updates or []
        if (allowed and update not in allowed) or (update == "chat_member" and update not in allowed):
            return "Обновите подключение бота: требуется тип обновлений " + update
        if member is not None:
            status = str(member.status)
            if status not in {"administrator", "creator"}:
                return "Назначьте бота администратором выбранного канала"
            if (
                scenario.trigger == "join_request"
                and status != "creator"
                and not bool(getattr(member, "can_invite_users", False))
            ):
                return "Выдайте боту право приглашать пользователей"
    except (TelegramAPIError, TokenDecryptionError, ValueError, OSError, TimeoutError):
        return "Не удалось проверить права Telegram. Повторите проверку"
    return ""


async def activate_scenario(session: AsyncSession, owner_id: int, flow_id: int) -> None:
    require_enabled()
    scenario = await session.scalar(select(FlowScenario).where(FlowScenario.flow_id == flow_id))
    if scenario is None:
        raise ContentValidationError("Сценарий не найден")
    scenario = await owned_scenario(session, owner_id, scenario.id, lock=True)
    from .content_compiler import AttachmentSpec, compile_step
    from .models import ContentAttachment
    from .rich_text import validate_rich_text

    version_id = await session.scalar(
        select(ContentFlowVersion.id).where(
            ContentFlowVersion.flow_id == flow_id, ContentFlowVersion.status == "draft"
        )
    )
    steps = await session.scalars(select(ContentStep).where(ContentStep.version_id == version_id))
    for step in steps:
        media = list(
            await session.scalars(select(ContentAttachment).where(ContentAttachment.step_id == step.id))
        )
        compiled = compile_step(
            step.payload,
            [
                AttachmentSpec(a.media_type, a.storage_key, a.original_name, a.mime_type, a.size, a.payload)
                for a in media
            ],
        )
        if not compiled:
            raise ContentValidationError("Добавьте текст или файл в каждое сообщение")
        for operation in compiled:
            validate_rich_text(operation.payload)
            if operation.operation_type == "text" and not str(operation.payload.get("text", "")).strip():
                raise ContentValidationError("Добавьте текст или удалите пустое сообщение")
    issue = await rights_error(session, scenario)
    if issue:
        raise ContentValidationError(issue)
    scenario.enabled, scenario.availability_error = True, ""
    scenario.revision += 1


async def update_scenario(
    session: AsyncSession, owner_id: int, scenario_id: int, expected_revision: int, values: dict[str, Any]
) -> FlowScenario:
    require_enabled()
    scenario = await owned_scenario(session, owner_id, scenario_id, lock=True)
    if scenario.revision != expected_revision:
        raise DraftConflictError("Сценарий изменён в другом интерфейсе. Обновите данные; ваши поля сохранены")
    trigger = str(values.get("trigger", scenario.trigger))
    channel_id = await validate_channel(
        session, scenario.bot_id, trigger, values.get("channel_id", scenario.channel_id)
    )
    seconds = int(values.get("idle_seconds", scenario.idle_seconds))
    name = str(values.get("name", "")).strip()
    if not 60 <= seconds <= MAX_DELAY_SECONDS or len(name) > 128:
        raise ContentValidationError(
            "Допустимый интервал — от 1 минуты до 180 дней, название — до 128 символов"
        )
    flow = await session.get(ContentFlow, scenario.flow_id)
    assert flow is not None
    if name:
        flow.name = name
    scenario.trigger, scenario.channel_id, scenario.idle_seconds = trigger, channel_id, seconds
    scenario.repeat = bool(values.get("repeat", scenario.repeat))
    scenario.continue_after_subscription = bool(
        values.get("continue_after_subscription", scenario.continue_after_subscription)
    )
    enabled = bool(values.get("enabled", scenario.enabled))
    if enabled:
        published = await session.scalar(
            select(ContentFlowVersion.id).where(
                ContentFlowVersion.flow_id == flow.id, ContentFlowVersion.status == "published"
            )
        )
        if published is None:
            raise ContentValidationError("Сначала опубликуйте цепочку сценария")
        issue = await rights_error(session, scenario)
        if issue:
            raise ContentValidationError(issue)
    scenario.enabled, scenario.availability_error = enabled, ""
    scenario.revision += 1
    await session.flush()
    return scenario


async def scenario_document(session: AsyncSession, scenario: FlowScenario) -> dict[str, Any]:
    flow = await session.get(ContentFlow, scenario.flow_id)
    assert flow is not None
    return {
        "id": scenario.id,
        "bot_id": scenario.bot_id,
        "flow_id": scenario.flow_id,
        "name": flow.name,
        "trigger": scenario.trigger,
        "channel_id": scenario.channel_id,
        "enabled": scenario.enabled,
        "idle_seconds": scenario.idle_seconds,
        "repeat": scenario.repeat,
        "continue_after_subscription": scenario.continue_after_subscription,
        "availability_error": scenario.availability_error,
        "revision": scenario.revision,
    }
