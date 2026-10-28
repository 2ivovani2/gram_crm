from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import urlsplit

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from .commercial import access_for_owner
from .delays import MAX_DELAY_SECONDS
from .models import (
    Channel,
    ContentAttachment,
    ContentFlow,
    ContentFlowVersion,
    ContentKeyboard,
    ContentKeyboardButton,
    ContentStep,
    EditorMedia,
    EventLog,
    FlowChannelAssignment,
    ManagedBot,
    RotationChannel,
)


def flow_timeline_seconds(version: ContentFlowVersion, steps: list[ContentStep]) -> int:
    """Return the time at which the final flow step becomes runnable."""
    return int(version.first_delay_seconds) + sum(
        int(step.delay_after_seconds) for step in steps[:-1]
    )


class ContentValidationError(ValueError):
    pass


class DraftConflictError(ContentValidationError):
    pass


class ContentSetupLocked(ContentValidationError):
    pass


async def check_draft_revision(
    session: AsyncSession, owner_id: int, expected: int | None, *,
    version_id: int | None = None, step_id: int | None = None, flow_id: int | None = None,
) -> ContentFlowVersion:
    await lock_content_bot(session, owner_id, version_id=version_id, step_id=step_id, flow_id=flow_id)
    query = select(ContentFlowVersion).join(ContentFlow).join(ManagedBot).where(
        ManagedBot.owner_id == owner_id, ContentFlowVersion.status == "draft",
    )
    if step_id is not None:
        query = query.join(ContentStep).where(ContentStep.id == step_id)
    elif version_id is not None:
        query = query.where(ContentFlowVersion.id == version_id)
    else:
        query = query.where(ContentFlowVersion.flow_id == flow_id)
    version = await session.scalar(query.with_for_update(of=ContentFlowVersion)
                                   .execution_options(populate_existing=True))
    if version is None:
        raise ContentValidationError("Черновик уже недоступен. Откройте цепочку заново.")
    if expected is None or version.edit_revision != expected:
        raise DraftConflictError("Цепочка изменена в другом интерфейсе. Ваши правки не применены. Откройте актуальную цепочку и повторите изменение.")
    return version


MAX_KEYBOARD_ROWS = 15
MAX_KEYBOARD_BUTTONS_PER_ROW = 3
MAX_KEYBOARD_BUTTON_TEXT_LENGTH = 128
MAX_KEYBOARD_URL_LENGTH = 1024
MAX_FLOW_STEPS = 5
MAX_BUSINESS_FLOW_STEPS = 20
MAX_FLOW_ATTACHMENTS = 5
MAX_BUSINESS_FLOW_ATTACHMENTS = 10


def flow_step_limit(kind: str, plan_slug: str | None) -> int:
    return MAX_BUSINESS_FLOW_STEPS if plan_slug == "business" else MAX_FLOW_STEPS


async def owner_flow_step_limit(session: AsyncSession, owner_id: int, kind: str) -> int:
    access = await access_for_owner(session, owner_id)
    return flow_step_limit(kind, access.plan_slug)


def flow_attachment_limit(plan_slug: str | None) -> int:
    return MAX_BUSINESS_FLOW_ATTACHMENTS if plan_slug == "business" else MAX_FLOW_ATTACHMENTS


async def owner_flow_attachment_limit(session: AsyncSession, owner_id: int) -> int:
    access = await access_for_owner(session, owner_id)
    return flow_attachment_limit(access.plan_slug)


async def has_long_published_welcome(session: AsyncSession, owner_id: int) -> bool:
    flow_id = await session.scalar(
        select(ContentFlow.id)
        .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
        .join(ContentFlowVersion, ContentFlowVersion.flow_id == ContentFlow.id)
        .join(ContentStep, ContentStep.version_id == ContentFlowVersion.id)
        .where(ManagedBot.owner_id == owner_id,
               ContentFlowVersion.status == "published", ContentFlow.is_active.is_(True))
        .group_by(ContentFlow.id)
        .having(func.count(ContentStep.id) > MAX_FLOW_STEPS)
        .limit(1)
    )
    return flow_id is not None


async def _flow_usage(session: AsyncSession, version_id: int) -> tuple[int, int]:
    step_count = int(
        await session.scalar(
            select(func.count(ContentStep.id)).where(ContentStep.version_id == version_id)
        )
        or 0
    )
    attachment_count = int(
        await session.scalar(
            select(func.count(ContentAttachment.id))
            .join(ContentStep, ContentStep.id == ContentAttachment.step_id)
            .where(ContentStep.version_id == version_id)
        )
        or 0
    )
    return step_count, attachment_count


def _validate_flow_limits(
    step_count: int, attachment_count: int, *,
    max_steps: int = MAX_FLOW_STEPS, max_attachments: int = MAX_FLOW_ATTACHMENTS,
) -> None:
    if step_count > max_steps:
        raise ContentValidationError(
            f"В одной цепочке можно сохранить не более {max_steps} сообщений"
            + (". Для 6–20 сообщений требуется Business" if max_steps == MAX_FLOW_STEPS else "")
        )
    if attachment_count > max_attachments:
        raise ContentValidationError(
            f"В одной цепочке можно сохранить не более {max_attachments} файлов"
        )


def _validate_button_url(value: str, *, row: int, button: int) -> None:
    location = f"Ряд {row}, кнопка {button}"
    if len(value) > MAX_KEYBOARD_URL_LENGTH:
        raise ContentValidationError(
            f"{location}: ссылка длиннее {MAX_KEYBOARD_URL_LENGTH} символов"
        )
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value):
        raise ContentValidationError(f"{location}: ссылка не должна содержать пробелы")
    if "\\" in value:
        raise ContentValidationError(f"{location}: ссылка содержит недопустимый символ \\")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        _ = parsed.port  # Access validates a malformed port.
    except ValueError as exc:
        raise ContentValidationError(f"{location}: некорректная ссылка") from exc
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ContentValidationError(
            f"{location}: ссылка должна начинаться с http:// или https://"
        )
    if not parsed.netloc or not hostname:
        raise ContentValidationError(f"{location}: в ссылке отсутствует адрес сайта")
    try:
        encoded_hostname = hostname.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ContentValidationError(f"{location}: некорректный адрес сайта") from exc
    labels = encoded_hostname.rstrip(".").split(".")
    if not labels or any(
        not label
        or len(label) > 63
        or label.startswith("-")
        or label.endswith("-")
        or not all(character.isalnum() or character == "-" for character in label)
        for label in labels
    ):
        raise ContentValidationError(f"{location}: некорректный адрес сайта")


def validate_step_keyboard(keyboard: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a keyboard before replacing persisted data."""

    kind = str(keyboard.get("kind") or "")
    if kind not in {"inline", "reply"}:
        raise ContentValidationError("Тип клавиатуры должен быть inline или reply")
    rows = keyboard.get("rows")
    if not isinstance(rows, list) or not rows:
        raise ContentValidationError("Добавьте хотя бы одну кнопку")
    if len(rows) > MAX_KEYBOARD_ROWS:
        raise ContentValidationError(f"Можно добавить не более {MAX_KEYBOARD_ROWS} рядов")

    normalized_rows: list[list[dict[str, str]]] = []
    for row_index, row in enumerate(rows, start=1):
        if not isinstance(row, list) or not row:
            raise ContentValidationError(f"Ряд {row_index}: добавьте хотя бы одну кнопку")
        if len(row) > MAX_KEYBOARD_BUTTONS_PER_ROW:
            raise ContentValidationError(
                f"Ряд {row_index}: можно добавить не более "
                f"{MAX_KEYBOARD_BUTTONS_PER_ROW} кнопок"
            )
        normalized_row: list[dict[str, str]] = []
        for button_index, raw in enumerate(row, start=1):
            if not isinstance(raw, dict):
                raise ContentValidationError(
                    f"Ряд {row_index}, кнопка {button_index}: неверный формат"
                )
            location = f"Ряд {row_index}, кнопка {button_index}"
            text_value = str(raw.get("text") or "").strip()
            action = str(raw.get("action_type") or ("text" if kind == "reply" else "callback"))
            value = str(raw.get("value") or text_value).strip()
            style = str(raw.get("style") or "default")
            if not text_value:
                raise ContentValidationError(f"{location}: укажите название")
            if len(text_value) > MAX_KEYBOARD_BUTTON_TEXT_LENGTH:
                raise ContentValidationError(
                    f"{location}: название длиннее {MAX_KEYBOARD_BUTTON_TEXT_LENGTH} символов"
                )
            if action not in {"url", "callback", "text", "subscribe"}:
                raise ContentValidationError(f"{location}: неподдерживаемое действие")
            if kind == "reply" and action != "text":
                raise ContentValidationError(f"{location}: reply-кнопка поддерживает только текст")
            if kind == "inline" and action == "text":
                raise ContentValidationError(f"{location}: inline-кнопке нужна ссылка или callback")
            if action == "callback" and (not value or len(value.encode()) > 64):
                raise ContentValidationError(f"{location}: callback должен занимать от 1 до 64 байт")
            if action == "url":
                _validate_button_url(value, row=row_index, button=button_index)
            if action == "subscribe":
                if kind != "inline":
                    raise ContentValidationError(f"{location}: подписка доступна только inline-кнопке")
                value = ""
            if style not in {"default", "primary", "success", "danger"}:
                raise ContentValidationError(f"{location}: неподдерживаемый стиль")
            normalized_row.append(
                {"text": text_value, "action_type": action, "value": value, "style": style}
            )
        normalized_rows.append(normalized_row)
    return {
        "kind": kind,
        "settings": keyboard.get("settings") if isinstance(keyboard.get("settings"), dict) else {},
        "rows": normalized_rows,
    }


@dataclass(frozen=True)
class DraftSnapshot:
    flow: ContentFlow
    version: ContentFlowVersion
    steps: list[ContentStep]


@dataclass(frozen=True)
class BotTemplateCopyResult:
    flows: int
    versions: int
    steps: int


async def clone_bot_configuration(
    session: AsyncSession,
    owner_id: int,
    source_bot_id: int,
    destination_bot_id: int,
    *,
    business_enabled: bool,
) -> BotTemplateCopyResult:
    """Copy reusable bot configuration without operational or customer data."""

    if source_bot_id == destination_bot_id:
        raise ContentValidationError("Нельзя использовать нового бота как его собственный шаблон")
    bots = list(
        (
            await session.scalars(
                select(ManagedBot)
                .where(
                    ManagedBot.id.in_([source_bot_id, destination_bot_id]),
                    ManagedBot.owner_id == owner_id,
                    ManagedBot.is_active.is_(True),
                )
                .order_by(ManagedBot.id)
                .with_for_update(key_share=True)
            )
        ).all()
    )
    by_id = {bot.id: bot for bot in bots}
    source = by_id.get(source_bot_id)
    destination = by_id.get(destination_bot_id)
    if source is None or destination is None:
        raise ContentValidationError("Исходный или новый бот не найден")
    from .setup_access import assert_content_edit_allowed
    await assert_content_edit_allowed(session, destination.id)
    existing_flows = int(
        await session.scalar(
            select(func.count(ContentFlow.id)).where(ContentFlow.bot_id == destination.id, ContentFlow.setup_request_id.is_(None))
        )
        or 0
    )
    if existing_flows:
        raise ContentValidationError("Шаблон для этого бота уже был применён")
    has_rotation = bool(
        await session.scalar(
            select(RotationChannel.id)
            .join(Channel, Channel.id == RotationChannel.channel_id)
            .where(
                Channel.bot_id == source.id,
                (RotationChannel.is_enabled.is_(True) | RotationChannel.is_priority.is_(True)),
            )
            .limit(1)
        )
    )
    if has_rotation and not business_enabled:
        raise ContentValidationError(
            "В шаблоне настроена Business-ротация. Подключите Business или начните с нуля"
        )
    if not business_enabled:
        long_version = await session.scalar(
            select(ContentFlowVersion.id)
            .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
            .join(ContentStep, ContentStep.version_id == ContentFlowVersion.id)
            .where(ContentFlow.bot_id == source.id, ContentFlow.setup_request_id.is_(None))
            .group_by(ContentFlowVersion.id)
            .having(func.count(ContentStep.id) > MAX_FLOW_STEPS)
            .limit(1)
        )
        if long_version is not None:
            raise ContentValidationError(
                "Для копирования приветствия с 6–20 сообщениями требуется Business"
            )

    destination.welcome_delay_seconds = source.welcome_delay_seconds
    destination.approval_delay_seconds = source.approval_delay_seconds
    destination.auto_approve = source.auto_approve

    source_flows = list(
        (
            await session.scalars(
                select(ContentFlow)
                .where(ContentFlow.bot_id == source.id, ContentFlow.setup_request_id.is_(None))
                .order_by(ContentFlow.id)
            )
        ).all()
    )
    version_count = 0
    step_count = 0
    for source_flow in source_flows:
        target_flow = ContentFlow(
            bot_id=destination.id,
            name=source_flow.name,
            kind=source_flow.kind,
            assignment_mode=source_flow.assignment_mode,
            is_active=source_flow.is_active,
        )
        session.add(target_flow)
        await session.flush()
        versions = list(
            (
                await session.scalars(
                    select(ContentFlowVersion)
                    .where(ContentFlowVersion.flow_id == source_flow.id)
                    .order_by(ContentFlowVersion.version, ContentFlowVersion.id)
                )
            ).all()
        )
        if source_flow.kind == "scenario":
            from .models import FlowScenario
            config = await session.scalar(select(FlowScenario).where(FlowScenario.flow_id == source_flow.id))
            if config is not None:
                # Channel identities belong to one bot; a copied trigger needs explicit reconnection.
                target_channel = None
                if config.channel_id is not None:
                    channel_chat = await session.scalar(select(Channel.telegram_id).where(Channel.id == config.channel_id))
                    target_channel = await session.scalar(select(Channel.id).where(Channel.bot_id == destination.id,
                        Channel.telegram_id == channel_chat, Channel.is_active.is_(True), Channel.connection_enabled.is_(True)))
                session.add(FlowScenario(bot_id=destination.id, flow_id=target_flow.id, trigger=config.trigger,
                    channel_id=target_channel, enabled=False, idle_seconds=config.idle_seconds,
                    repeat=config.repeat, continue_after_subscription=config.continue_after_subscription,
                    availability_error="Выберите подключённый канал этого бота" if config.trigger in {"joined", "join_request"} and target_channel is None else "Проверьте настройки и включите сценарий"))
        for source_version in versions:
            target_version = ContentFlowVersion(
                flow_id=target_flow.id,
                version=source_version.version,
                status=source_version.status,
                author_telegram_id=source_version.author_telegram_id,
                first_delay_seconds=source_version.first_delay_seconds,
                button_style=source_version.button_style,
                legacy_version_id=None,
                published_at=source_version.published_at,
            )
            session.add(target_version)
            await session.flush()
            steps = list(
                (
                    await session.scalars(
                        select(ContentStep)
                        .where(ContentStep.version_id == source_version.id)
                        .order_by(ContentStep.position, ContentStep.id)
                    )
                ).all()
            )
            for source_step in steps:
                await _clone_step(session, source_step, target_version.id, source_step.position)
            version_count += 1
            step_count += len(steps)
    session.add(
        EventLog(
            bot_id=destination.id,
            owner_id=owner_id,
            event_type="bot_template_applied",
            message="Bot configuration copied from an owned template",
            context={
                "source_bot_id": source.id,
                "flows": len(source_flows),
                "versions": version_count,
                "steps": step_count,
            },
        )
    )
    await session.commit()
    return BotTemplateCopyResult(len(source_flows), version_count, step_count)


async def lock_content_bot(
    session: AsyncSession, owner_id: int, *, bot_id: int | None = None,
    flow_id: int | None = None, version_id: int | None = None, step_id: int | None = None,
) -> None:
    """Serialize current ownership with transfer before locking content rows."""
    statement = select(ManagedBot.id).where(
        ManagedBot.owner_id == owner_id, ManagedBot.is_active.is_(True),
    )
    if bot_id is not None:
        statement = statement.where(ManagedBot.id == bot_id)
    else:
        statement = statement.join(ContentFlow, ContentFlow.bot_id == ManagedBot.id)
        if flow_id is not None:
            statement = statement.where(ContentFlow.id == flow_id)
        else:
            statement = statement.join(ContentFlowVersion, ContentFlowVersion.flow_id == ContentFlow.id)
            if version_id is not None:
                statement = statement.where(ContentFlowVersion.id == version_id)
            elif step_id is not None:
                statement = statement.join(ContentStep, ContentStep.version_id == ContentFlowVersion.id)
                statement = statement.where(ContentStep.id == step_id)
            else:
                raise ValueError("A content resource is required")
    locked_bot_id = await session.scalar(statement.with_for_update(of=ManagedBot, key_share=True))
    if locked_bot_id is None:
        raise ContentValidationError("Content bot was not found")
    from .setup_access import assert_content_edit_allowed
    await assert_content_edit_allowed(session, int(locked_bot_id), flow_id=flow_id,
        version_id=version_id, step_id=step_id)


async def _owned_flow(
    session: AsyncSession, owner_id: int, flow_id: int, *, lock: bool = False
) -> ContentFlow:
    if lock:
        await lock_content_bot(session, owner_id, flow_id=flow_id)
    statement = (
        select(ContentFlow)
        .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
        .where(
            ContentFlow.id == flow_id,
            ManagedBot.owner_id == owner_id,
            ManagedBot.is_active.is_(True),
        )
    )
    if lock:
        statement = statement.with_for_update(of=ContentFlow)
    flow = await session.scalar(statement)
    if flow is None:
        raise ContentValidationError("Content flow was not found")
    return flow


async def ensure_default_content_flow(
    session: AsyncSession, bot_id: int, owner_id: int, *, kind: str
) -> ContentFlow:
    await lock_content_bot(session, owner_id, bot_id=bot_id)
    if kind not in {"welcome", "farewell"}:
        raise ContentValidationError("Unsupported content flow kind")
    owned = await session.scalar(
        select(ManagedBot.id).where(
            ManagedBot.id == bot_id,
            ManagedBot.owner_id == owner_id,
            ManagedBot.is_active.is_(True),
        )
    )
    if owned is None:
        raise ContentValidationError("Bot was not found")
    name = "Приветствие" if kind == "welcome" else "Прощание"
    flow_id = await session.scalar(
        insert(ContentFlow)
        .values(
            bot_id=bot_id,
            name=name,
            kind=kind,
            assignment_mode="all",
            is_active=True,
        )
        .on_conflict_do_nothing(constraint="uq_content_flow_bot_kind_name")
        .returning(ContentFlow.id)
    )
    if flow_id is None:
        flow_id = await session.scalar(
            select(ContentFlow.id).where(
                ContentFlow.bot_id == bot_id,
                ContentFlow.kind == kind,
                ContentFlow.name == name,
            )
        )
    flow = await session.get(ContentFlow, flow_id)
    if flow is None:
        raise RuntimeError("Content flow upsert failed")
    await session.commit()
    return flow


async def ensure_default_welcome_flow(session: AsyncSession, bot_id: int, owner_id: int) -> ContentFlow:
    return await ensure_default_content_flow(session, bot_id, owner_id, kind="welcome")


async def ensure_default_farewell_flow(session: AsyncSession, bot_id: int, owner_id: int) -> ContentFlow:
    return await ensure_default_content_flow(session, bot_id, owner_id, kind="farewell")


async def _clone_step(
    session: AsyncSession, source: ContentStep, target_version_id: int, position: int
) -> ContentStep:
    target = ContentStep(
        version_id=target_version_id,
        position=position,
        payload=copy.deepcopy(source.payload),
        delay_after_seconds=source.delay_after_seconds,
    )
    session.add(target)
    await session.flush()
    attachments = list(
        (
            await session.scalars(
                select(ContentAttachment)
                .where(ContentAttachment.step_id == source.id)
                .order_by(ContentAttachment.position, ContentAttachment.id)
            )
        ).all()
    )
    session.add_all(
        [
            ContentAttachment(
                step_id=target.id,
                position=item.position,
                media_type=item.media_type,
                storage_key=item.storage_key,
                original_name=item.original_name,
                mime_type=item.mime_type,
                size=item.size,
                payload=copy.deepcopy(item.payload),
            )
            for item in attachments
        ]
    )
    keyboard = await session.scalar(select(ContentKeyboard).where(ContentKeyboard.step_id == source.id))
    if keyboard is not None:
        target_keyboard = ContentKeyboard(
            step_id=target.id,
            kind=keyboard.kind,
            settings=copy.deepcopy(keyboard.settings),
        )
        session.add(target_keyboard)
        await session.flush()
        buttons = list(
            (
                await session.scalars(
                    select(ContentKeyboardButton)
                    .where(ContentKeyboardButton.keyboard_id == keyboard.id)
                    .order_by(
                        ContentKeyboardButton.row,
                        ContentKeyboardButton.position,
                        ContentKeyboardButton.id,
                    )
                )
            ).all()
        )
        session.add_all(
            [
                ContentKeyboardButton(
                    keyboard_id=target_keyboard.id,
                    row=button.row,
                    position=button.position,
                    text=button.text,
                    action_type=button.action_type,
                    value=button.value,
                    style=button.style,
                )
                for button in buttons
            ]
        )
    return target


async def open_draft(
    session: AsyncSession, owner_id: int, flow_id: int, author_telegram_id: int
) -> ContentFlowVersion:
    flow = await _owned_flow(session, owner_id, flow_id, lock=True)
    existing = await session.scalar(
        select(ContentFlowVersion).where(
            ContentFlowVersion.flow_id == flow.id,
            ContentFlowVersion.status == "draft",
        )
    )
    if existing is not None:
        return existing
    next_version = (
        int(
            await session.scalar(
                select(func.max(ContentFlowVersion.version)).where(ContentFlowVersion.flow_id == flow.id)
            )
            or 0
        )
        + 1
    )
    published = await session.scalar(
        select(ContentFlowVersion).where(
            ContentFlowVersion.flow_id == flow.id,
            ContentFlowVersion.status == "published",
        )
    )
    draft = ContentFlowVersion(
        flow_id=flow.id,
        version=next_version,
        status="draft",
        author_telegram_id=author_telegram_id,
        first_delay_seconds=published.first_delay_seconds if published else 0,
        button_style=published.button_style if published else None,
    )
    session.add(draft)
    await session.flush()
    if published is not None:
        steps = list(
            (
                await session.scalars(
                    select(ContentStep)
                    .where(ContentStep.version_id == published.id)
                    .order_by(ContentStep.position, ContentStep.id)
                )
            ).all()
        )
        for step in steps:
            await _clone_step(session, step, draft.id, step.position)
    await session.commit()
    return draft


async def draft_snapshot(
    session: AsyncSession, owner_id: int, version_id: int, *, lock: bool = False,
) -> DraftSnapshot:
    if lock:
        await lock_content_bot(session, owner_id, version_id=version_id)
    row = (
        await session.execute(
            select(ContentFlowVersion, ContentFlow)
            .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
            .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
            .where(
                ContentFlowVersion.id == version_id,
                ContentFlowVersion.status == "draft",
                ManagedBot.owner_id == owner_id,
            )
        )
    ).one_or_none()
    if row is None:
        raise ContentValidationError("Editable draft was not found")
    version, flow = row
    steps = list(
        (
            await session.scalars(
                select(ContentStep)
                .where(ContentStep.version_id == version.id)
                .order_by(ContentStep.position, ContentStep.id)
            )
        ).all()
    )
    return DraftSnapshot(flow, version, steps)


async def add_draft_step(
    session: AsyncSession,
    owner_id: int,
    version_id: int,
    payload: dict[str, Any],
    attachments: list[dict[str, Any]],
    *,
    delay_after_seconds: int = 1,
) -> ContentStep:
    await lock_content_bot(session, owner_id, version_id=version_id)
    version = await session.scalar(
        select(ContentFlowVersion)
        .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
        .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
        .where(
            ContentFlowVersion.id == version_id,
            ContentFlowVersion.status == "draft",
            ManagedBot.owner_id == owner_id,
        )
        .with_for_update(of=ContentFlowVersion)
    )
    if version is None:
        raise ContentValidationError("Editable draft was not found")
    if not 0 <= delay_after_seconds <= MAX_DELAY_SECONDS:
        raise ContentValidationError("Step delay must be between 0 and 180 days")
    step_count, attachment_count = await _flow_usage(session, version.id)
    flow = await session.get(ContentFlow, version.flow_id)
    if flow is None:
        raise ContentValidationError("Content flow was not found")
    _validate_flow_limits(step_count + 1, attachment_count + len(attachments),
                          max_steps=await owner_flow_step_limit(session, owner_id, flow.kind),
                          max_attachments=await owner_flow_attachment_limit(session, owner_id))
    max_position = await session.scalar(
        select(func.max(ContentStep.position)).where(ContentStep.version_id == version.id)
    )
    position = int(max_position) + 1 if max_position is not None else 0
    step = ContentStep(
        version_id=version.id,
        position=position,
        payload=payload,
        delay_after_seconds=delay_after_seconds,
    )
    session.add(step)
    await session.flush()
    session.add_all(
        [
            ContentAttachment(step_id=step.id, position=index, **attachment)
            for index, attachment in enumerate(attachments)
        ]
    )
    await session.commit()
    return step


async def set_step_delay(session: AsyncSession, owner_id: int, step_id: int, delay_seconds: int) -> None:
    await lock_content_bot(session, owner_id, step_id=step_id)
    if not 0 <= delay_seconds <= MAX_DELAY_SECONDS:
        raise ContentValidationError("Step delay must be between 0 and 180 days")
    await session.scalar(select(ContentFlowVersion).join(ContentStep)
        .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
        .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
        .where(ContentStep.id == step_id, ContentFlowVersion.status == "draft", ManagedBot.owner_id == owner_id)
        .with_for_update(of=ContentFlowVersion))
    result = await session.execute(
        update(ContentStep)
        .where(
            ContentStep.id == step_id,
            ContentStep.version_id.in_(
                select(ContentFlowVersion.id)
                .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
                .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
                .where(
                    ContentFlowVersion.status == "draft",
                    ManagedBot.owner_id == owner_id,
                )
            ),
        )
        .values(delay_after_seconds=delay_seconds)
    )
    if not cast(CursorResult[tuple[int]], result).rowcount:
        raise ContentValidationError("Editable step was not found")
    await session.commit()


async def set_step_link_preview(
    session: AsyncSession, owner_id: int, step_id: int, enabled: bool
) -> None:
    """Set the preview preference on an editable step without changing its content."""
    await lock_content_bot(session, owner_id, step_id=step_id)
    step = await session.scalar(
        select(ContentStep)
        .join(ContentFlowVersion, ContentFlowVersion.id == ContentStep.version_id)
        .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
        .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
        .where(
            ContentStep.id == step_id,
            ContentFlowVersion.status == "draft",
            ManagedBot.owner_id == owner_id,
        )
        .with_for_update(of=ContentFlowVersion)
    )
    if step is None:
        raise ContentValidationError("Editable step was not found")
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
    if not has_text:
        raise ContentValidationError("В этом шаге нет текстового сообщения со ссылкой")
    step.payload = {**step.payload, "link_preview_enabled": enabled}
    await session.commit()


async def move_step(session: AsyncSession, owner_id: int, step_id: int, direction: int) -> None:
    await lock_content_bot(session, owner_id, step_id=step_id)
    if direction not in {-1, 1}:
        raise ContentValidationError("Direction must be -1 or 1")
    step = await session.scalar(
        select(ContentStep)
        .join(ContentFlowVersion, ContentFlowVersion.id == ContentStep.version_id)
        .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
        .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
        .where(
            ContentStep.id == step_id,
            ContentFlowVersion.status == "draft",
            ManagedBot.owner_id == owner_id,
        )
        .with_for_update(of=ContentFlowVersion)
    )
    if step is None:
        raise ContentValidationError("Editable step was not found")
    other = await session.scalar(
        select(ContentStep).where(
            ContentStep.version_id == step.version_id,
            ContentStep.position == step.position + direction,
        )
    )
    if other is None:
        return
    original = step.position
    step.position = 2_000_000_000
    await session.flush()
    other.position = original
    await session.flush()
    step.position = original + direction
    await session.commit()


async def copy_step(session: AsyncSession, owner_id: int, step_id: int) -> ContentStep:
    await lock_content_bot(session, owner_id, step_id=step_id)
    step = await session.scalar(
        select(ContentStep)
        .join(ContentFlowVersion, ContentFlowVersion.id == ContentStep.version_id)
        .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
        .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
        .where(
            ContentStep.id == step_id,
            ContentFlowVersion.status == "draft",
            ManagedBot.owner_id == owner_id,
        )
        .with_for_update(of=ContentFlowVersion)
    )
    if step is None:
        raise ContentValidationError("Editable step was not found")
    copied_attachment_count = int(
        await session.scalar(
            select(func.count(ContentAttachment.id)).where(ContentAttachment.step_id == step.id)
        )
        or 0
    )
    step_count, attachment_count = await _flow_usage(session, step.version_id)
    version = await session.get(ContentFlowVersion, step.version_id)
    flow = await session.get(ContentFlow, version.flow_id) if version else None
    if flow is None:
        raise ContentValidationError("Content flow was not found")
    _validate_flow_limits(step_count + 1, attachment_count + copied_attachment_count,
                          max_steps=await owner_flow_step_limit(session, owner_id, flow.kind),
                          max_attachments=await owner_flow_attachment_limit(session, owner_id))
    await session.execute(
        update(ContentStep)
        .where(
            ContentStep.version_id == step.version_id,
            ContentStep.position > step.position,
        )
        .values(position=ContentStep.position + 100_000)
    )
    await session.execute(
        update(ContentStep)
        .where(
            ContentStep.version_id == step.version_id,
            ContentStep.position > 100_000,
        )
        .values(position=ContentStep.position - 99_999)
    )
    target = await _clone_step(session, step, step.version_id, step.position + 1)
    await session.commit()
    return target


async def replace_draft_step(
    session: AsyncSession,
    owner_id: int,
    step_id: int,
    payload: dict[str, Any],
    attachments: list[dict[str, Any]],
) -> list[str]:
    """Atomically replace a draft step while preserving position, delay and keyboard."""

    await lock_content_bot(session, owner_id, step_id=step_id)
    step = await session.scalar(
        select(ContentStep)
        .join(ContentFlowVersion, ContentFlowVersion.id == ContentStep.version_id)
        .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
        .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
        .where(
            ContentStep.id == step_id,
            ContentFlowVersion.status == "draft",
            ManagedBot.owner_id == owner_id,
        )
        .with_for_update(of=ContentFlowVersion)
    )
    if step is None:
        raise ContentValidationError("Editable step was not found")
    old_attachments = list(
        (
            await session.scalars(
                select(ContentAttachment)
                .where(ContentAttachment.step_id == step.id)
                .order_by(ContentAttachment.position, ContentAttachment.id)
            )
        ).all()
    )
    step_count, attachment_count = await _flow_usage(session, step.version_id)
    version = await session.get(ContentFlowVersion, step.version_id)
    flow = await session.get(ContentFlow, version.flow_id) if version else None
    if flow is None:
        raise ContentValidationError("Content flow was not found")
    _validate_flow_limits(
        step_count,
        attachment_count - len(old_attachments) + len(attachments),
        max_steps=await owner_flow_step_limit(session, owner_id, flow.kind),
        max_attachments=await owner_flow_attachment_limit(session, owner_id),
    )
    candidate_keys = [item.storage_key for item in old_attachments]
    await session.execute(
        delete(ContentAttachment).where(ContentAttachment.step_id == step.id)
    )
    if "link_preview_enabled" in step.payload and "link_preview_enabled" not in payload:
        payload = {**payload, "link_preview_enabled": step.payload["link_preview_enabled"]}
    step.payload = payload
    session.add_all(
        [
            ContentAttachment(step_id=step.id, position=index, **attachment)
            for index, attachment in enumerate(attachments)
        ]
    )
    await session.commit()
    if not candidate_keys:
        return []
    referenced = set(
        await session.scalars(
            select(ContentAttachment.storage_key).where(
                ContentAttachment.storage_key.in_(candidate_keys)
            )
        )
    )
    # Uploaded assets remain quota-accounted until the maintenance worker checks
    # all published/draft/broadcast/delivery references and deletes the object.
    referenced.update(await session.scalars(select(EditorMedia.descriptor["storage_key"].astext).where(
        EditorMedia.descriptor["storage_key"].astext.in_(candidate_keys),
    )))
    return sorted(set(candidate_keys) - referenced)


async def set_first_delay(session: AsyncSession, owner_id: int, version_id: int, delay_seconds: int) -> None:
    await lock_content_bot(session, owner_id, version_id=version_id)
    if not 0 <= delay_seconds <= MAX_DELAY_SECONDS:
        raise ContentValidationError("Initial delay must be between 0 and 180 days")
    result = await session.execute(
        update(ContentFlowVersion)
        .where(
            ContentFlowVersion.id == version_id,
            ContentFlowVersion.status == "draft",
            ContentFlowVersion.flow_id.in_(
                select(ContentFlow.id)
                .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
                .where(ManagedBot.owner_id == owner_id)
            ),
        )
        .values(first_delay_seconds=delay_seconds)
    )
    if not cast(CursorResult[tuple[int]], result).rowcount:
        raise ContentValidationError("Editable draft was not found")
    await session.commit()


BUTTON_STYLES = {"default", "primary", "success", "danger"}


async def set_chain_button_style(session: AsyncSession, owner_id: int, version_id: int, style: str | None) -> None:
    await lock_content_bot(session, owner_id, version_id=version_id)
    if style is not None and style not in BUTTON_STYLES:
        raise ContentValidationError("Неизвестный цвет кнопок")
    version = await session.scalar(
        select(ContentFlowVersion).where(
            ContentFlowVersion.id == version_id,
            ContentFlowVersion.status == "draft",
            ContentFlowVersion.flow_id.in_(select(ContentFlow.id).join(ManagedBot).where(
                ManagedBot.owner_id == owner_id, ManagedBot.is_active.is_(True))),
        ).with_for_update()
    )
    if version is None:
        raise ContentValidationError("Editable draft was not found")
    version.button_style = style
    await session.commit()


async def replace_step_keyboard(
    session: AsyncSession,
    owner_id: int,
    step_id: int,
    keyboard: dict[str, Any] | None,
) -> None:
    await lock_content_bot(session, owner_id, step_id=step_id)
    step = await session.scalar(
        select(ContentStep)
        .join(ContentFlowVersion, ContentFlowVersion.id == ContentStep.version_id)
        .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
        .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
        .where(
            ContentStep.id == step_id,
            ContentFlowVersion.status == "draft",
            ManagedBot.owner_id == owner_id,
        )
        .with_for_update(of=ContentFlowVersion)
    )
    if step is None:
        raise ContentValidationError("Editable step was not found")
    normalized_keyboard = validate_step_keyboard(keyboard) if keyboard is not None else None
    existing = await session.scalar(select(ContentKeyboard).where(ContentKeyboard.step_id == step.id))
    if existing is not None:
        await session.delete(existing)
        await session.flush()
    if normalized_keyboard is None:
        await session.commit()
        return
    kind = normalized_keyboard["kind"]
    rows = normalized_keyboard["rows"]
    target = ContentKeyboard(
        step_id=step.id,
        kind=kind,
        settings=normalized_keyboard["settings"],
    )
    session.add(target)
    await session.flush()
    for row_index, row in enumerate(rows):
        if not isinstance(row, list) or not row:
            continue
        for position, raw in enumerate(row):
            if not isinstance(raw, dict):
                raise ContentValidationError("Keyboard button is invalid")
            text_value = raw["text"]
            action = raw["action_type"]
            value = raw["value"]
            style = raw["style"]
            session.add(
                ContentKeyboardButton(
                    keyboard_id=target.id,
                    row=row_index,
                    position=position,
                    text=text_value,
                    action_type=action,
                    value=value,
                    style=style,
                )
            )
    await session.commit()


async def delete_step(session: AsyncSession, owner_id: int, step_id: int) -> list[str]:
    await lock_content_bot(session, owner_id, step_id=step_id)
    step = await session.scalar(
        select(ContentStep)
        .join(ContentFlowVersion, ContentFlowVersion.id == ContentStep.version_id)
        .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
        .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
        .where(
            ContentStep.id == step_id,
            ContentFlowVersion.status == "draft",
            ManagedBot.owner_id == owner_id,
        )
        .with_for_update(of=ContentFlowVersion)
    )
    if step is None:
        raise ContentValidationError("Editable step was not found")
    version_id, position = step.version_id, step.position
    candidate_keys = list(
        await session.scalars(
            select(ContentAttachment.storage_key).where(ContentAttachment.step_id == step.id)
        )
    )
    await session.delete(step)
    await session.flush()
    await session.execute(
        update(ContentStep)
        .where(ContentStep.version_id == version_id, ContentStep.position > position)
        .values(position=ContentStep.position + 100_000)
    )
    await session.execute(
        update(ContentStep)
        .where(ContentStep.version_id == version_id, ContentStep.position > 100_000)
        .values(position=ContentStep.position - 100_001)
    )
    await session.commit()
    if not candidate_keys:
        return []
    referenced = set(
        await session.scalars(
            select(ContentAttachment.storage_key).where(ContentAttachment.storage_key.in_(candidate_keys))
        )
    )
    # Uploaded assets remain quota-accounted until the maintenance worker checks
    # all published/draft/broadcast/delivery references and deletes the object.
    referenced.update(await session.scalars(select(EditorMedia.descriptor["storage_key"].astext).where(
        EditorMedia.descriptor["storage_key"].astext.in_(candidate_keys),
    )))
    return sorted(set(candidate_keys) - referenced)


async def publish_draft(session: AsyncSession, owner_id: int, version_id: int, *, activate_trigger: bool = True) -> ContentFlowVersion:
    from .setup_access import assert_setup_publish_allowed
    assert_setup_publish_allowed()
    await lock_content_bot(session, owner_id, version_id=version_id)
    version = await session.scalar(
        select(ContentFlowVersion)
        .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
        .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
        .where(
            ContentFlowVersion.id == version_id,
            ContentFlowVersion.status == "draft",
            ManagedBot.owner_id == owner_id,
        )
        .with_for_update(of=ContentFlowVersion)
    )
    if version is None:
        raise ContentValidationError("Editable draft was not found")
    if version.publish_conflict:
        raise DraftConflictError("Опубликованная версия обновлена настройщиком. Сначала сравните её с вашим черновиком и разрешите конфликт")
    steps = list(
        (
            await session.scalars(
                select(ContentStep)
                .where(ContentStep.version_id == version.id)
                .order_by(ContentStep.position, ContentStep.id)
            )
        ).all()
    )
    if not steps:
        raise ContentValidationError("Add at least one step before publishing")
    flow = await session.get(ContentFlow, version.flow_id)
    if flow is None:
        raise RuntimeError("Content flow disappeared")
    attachment_count = int(
        await session.scalar(
            select(func.count(ContentAttachment.id)).where(
                ContentAttachment.step_id.in_([step.id for step in steps])
            )
        )
        or 0
    )
    _validate_flow_limits(len(steps), attachment_count,
                          max_steps=await owner_flow_step_limit(session, owner_id, flow.kind),
                          max_attachments=await owner_flow_attachment_limit(session, owner_id))
    for step in steps[:-1]:
        if not 0 <= step.delay_after_seconds <= MAX_DELAY_SECONDS:
            raise ContentValidationError("Every non-final step needs a 0s–180d delay")
    steps[-1].delay_after_seconds = 0
    await session.execute(
        update(ContentFlowVersion)
        .where(
            ContentFlowVersion.flow_id == version.flow_id,
            ContentFlowVersion.status == "published",
        )
        .values(status="archived")
    )
    if flow.kind == "scenario" and activate_trigger:
        from .scenario_service import activate_scenario
        await activate_scenario(session, owner_id, flow.id)
    version.status = "published"
    version.published_at = datetime.now(UTC)
    session.add(
        EventLog(
            bot_id=flow.bot_id,
            owner_id=owner_id,
            event_type="content_flow_published",
            message=f"{flow.kind.capitalize()} content flow published",
            context={"flow_id": flow.id, "version": version.version, "steps": len(steps)},
        )
    )
    await session.commit()
    return version


async def set_flow_assignments(
    session: AsyncSession,
    owner_id: int,
    flow_id: int,
    channel_ids: list[int] | None,
) -> None:
    flow = await _owned_flow(session, owner_id, flow_id, lock=True)
    if flow.kind == "scenario":
        raise ContentValidationError("Канал сценария выбирается в настройках триггера")
    await session.execute(delete(FlowChannelAssignment).where(FlowChannelAssignment.flow_id == flow.id))
    if channel_ids is None:
        flow.assignment_mode = "all"
    else:
        unique_ids = sorted(set(channel_ids))
        valid_ids = set(
            await session.scalars(
                select(Channel.id).where(
                    Channel.bot_id == flow.bot_id,
                    Channel.id.in_(unique_ids),
                    Channel.is_active.is_(True),
                )
            )
        )
        if valid_ids != set(unique_ids):
            raise ContentValidationError(
                "Один или несколько выбранных каналов отключены или недоступны этому боту. "
                "Откройте цепочку заново и выберите доступные каналы."
            )
        flow.assignment_mode = "selected"
        session.add_all([FlowChannelAssignment(flow_id=flow.id, channel_id=item) for item in unique_ids])
    await session.commit()
