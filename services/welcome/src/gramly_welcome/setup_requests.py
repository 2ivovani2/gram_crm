"""Request-scoped drafts; only the owner can publish the reviewed package."""

from __future__ import annotations

import hashlib
import re
import secrets
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .content_service import ContentValidationError, DraftConflictError, _clone_step, publish_draft
from .db import owner_transaction
from .idempotency import request_digest
from .models import (
    ContentAttachment,
    ContentFlow,
    ContentFlowVersion,
    ContentKeyboard,
    ContentKeyboardButton,
    ContentSetupBot,
    ContentSetupEvent,
    ContentSetupFlow,
    ContentSetupMedia,
    ContentSetupRequest,
    ContentStep,
    EditorMedia,
    FlowScenario,
    ManagedBot,
    Owner,
    OwnerControlState,
    OwnerNotification,
)
from .setup_access import OPEN_SETUP_STATUSES, content_setup_scope, setup_scope

STATUSES = {
    "sent": "Отправлена",
    "accepted": "Принята в работу",
    "in_work": "В работе",
    "awaiting_owner": "Ждёт принятия клиентом",
    "published": "Опубликовано",
    "cancelled_by_owner": "Отменена клиентом",
    "cancelled_by_configurer": "Отменена адресатом",
}
SCENARIO_FIELDS = (
    "trigger",
    "channel_id",
    "idle_seconds",
    "repeat",
    "continue_after_subscription",
    "enabled",
)


async def authorized(
    session: AsyncSession, request_id: int, actor: Owner, *, lock: bool = False
) -> ContentSetupRequest:
    query = select(ContentSetupRequest).where(
        ContentSetupRequest.id == request_id,
        or_(
            ContentSetupRequest.owner_id == actor.id,
            (ContentSetupRequest.delegate_owner_id == actor.id)
            & (ContentSetupRequest.delegate_telegram_id == actor.telegram_id),
        ),
    )
    item = await session.scalar(query.with_for_update() if lock else query)
    if item is None:
        raise LookupError("Заявка не найдена")
    return item


def require_role(item: ContentSetupRequest, actor: Owner, role: str) -> None:
    allowed = (
        item.owner_id == actor.id
        if role == "owner"
        else (item.delegate_owner_id == actor.id and item.delegate_telegram_id == actor.telegram_id)
    )
    if not allowed:
        raise PermissionError("Действие недоступно для этой роли")


def check_revision(item: ContentSetupRequest, expected: int) -> None:
    if item.status_revision != expected:
        raise DraftConflictError("Заявка изменилась. Обновите данные и повторите действие")


async def log_event(
    session: AsyncSession,
    item: ContentSetupRequest,
    actor: Owner,
    kind: str,
    *,
    key: str | None = None,
    comment: str = "",
    context: dict[str, Any] | None = None,
) -> None:
    if len(comment) > 2000:
        raise ContentValidationError("Комментарий — до 2000 символов")
    session.add(
        ContentSetupEvent(
            request_id=item.id,
            actor_id=actor.id,
            actor_telegram_id=actor.telegram_id,
            kind=kind,
            event_key=key or secrets.token_hex(16),
            comment=comment,
            context=context or {},
        )
    )
    await session.flush()
    if kind in {"access_granted", "take", "start", "submit", "return", "cancel", "published", "comment"}:
        recipient = item.delegate_owner_id if actor.id == item.owner_id else item.owner_id
        if recipient is not None and recipient != actor.id:
            target = await session.get(Owner, recipient)
            if target is not None and (await session.get(OwnerControlState, target.telegram_id)) is not None:
                from .config import get_settings

                sequence = (
                    int(
                        await session.scalar(
                            select(func.max(OwnerNotification.sequence)).where(
                                OwnerNotification.owner_id == recipient
                            )
                        )
                        or 0
                    )
                    + 1
                )
                await session.execute(
                    insert(OwnerNotification)
                    .values(
                        owner_id=recipient,
                        kind="content_setup",
                        dedupe_key=f"setup:{item.id}:{kind}:{key or item.status_revision}",
                        sequence=sequence,
                        status="pending",
                        due_at=datetime.now(UTC),
                        payload={
                            "title": f"Настройка приветок #{item.id}",
                            "body": STATUSES[item.status] + ("\n" + comment if comment else ""),
                            "button_text": "Открыть заявку",
                            "button_url": get_settings().mini_app_url + f"?section=setup&request={item.id}",
                        },
                    )
                    .on_conflict_do_nothing(constraint="uq_owner_notification_dedupe")
                )


async def snapshot(session: AsyncSession, flow_id: int | None, status: str = "published") -> dict[str, Any]:
    flow = await session.get(ContentFlow, flow_id) if flow_id is not None else None
    if flow is None:
        return {}
    version = await session.scalar(
        select(ContentFlowVersion).where(
            ContentFlowVersion.flow_id == flow.id, ContentFlowVersion.status == status
        )
    )
    scenario = await session.scalar(select(FlowScenario).where(FlowScenario.flow_id == flow.id))
    result: dict[str, Any] = {
        "flow_id": flow.id,
        "name": flow.name,
        "kind": flow.kind,
        "active": flow.is_active,
        "assignment_mode": flow.assignment_mode,
        "scenario": {key: getattr(scenario, key) for key in SCENARIO_FIELDS} if scenario else None,
        "version_id": version.id if version else None,
        "steps": [],
    }
    if version is None:
        return result
    result.update(first_delay_seconds=version.first_delay_seconds, button_style=version.button_style)
    for step in await session.scalars(
        select(ContentStep).where(ContentStep.version_id == version.id).order_by(ContentStep.position)
    ):
        media = list(
            await session.scalars(
                select(ContentAttachment)
                .where(ContentAttachment.step_id == step.id)
                .order_by(ContentAttachment.position)
            )
        )
        keyboard = await session.scalar(select(ContentKeyboard).where(ContentKeyboard.step_id == step.id))
        buttons = (
            list(
                await session.scalars(
                    select(ContentKeyboardButton)
                    .where(ContentKeyboardButton.keyboard_id == keyboard.id)
                    .order_by(ContentKeyboardButton.row, ContentKeyboardButton.position)
                )
            )
            if keyboard
            else []
        )
        result["steps"].append(
            {
                "payload": deepcopy(step.payload),
                "delay_after_seconds": step.delay_after_seconds,
                "attachments": [
                    {
                        key: getattr(a, key)
                        for key in (
                            "media_type",
                            "storage_key",
                            "original_name",
                            "mime_type",
                            "size",
                            "payload",
                        )
                    }
                    for a in media
                ],
                "keyboard": {
                    "kind": keyboard.kind,
                    "settings": keyboard.settings,
                    "buttons": [
                        {
                            key: getattr(b, key)
                            for key in ("row", "position", "text", "action_type", "value", "style")
                        }
                        for b in buttons
                    ],
                }
                if keyboard
                else None,
            }
        )
    return result


async def preserve_media(
    session: AsyncSession, request_id: int, descriptor: dict[str, Any], asset_id: Any = None
) -> None:
    key = descriptor["storage_key"]
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})
    existing = await session.scalar(
        select(ContentSetupMedia).where(
            ContentSetupMedia.request_id == request_id, ContentSetupMedia.storage_key == key
        )
    )
    if existing:
        return
    asset = (
        await session.get(EditorMedia, asset_id)
        if asset_id
        else await session.scalar(
            select(EditorMedia).where(EditorMedia.descriptor["storage_key"].astext == key).limit(1)
        )
    )
    if asset is None:
        owner_id = await session.scalar(
            select(ContentSetupRequest.owner_id).where(ContentSetupRequest.id == request_id)
        )
        asset = EditorMedia(owner_id=owner_id, descriptor=deepcopy(descriptor), upload_status="ready")
        session.add(asset)
        await session.flush()
    elif asset.upload_status != "ready":
        raise ContentValidationError("Файл уже очищается. Загрузите его заново")
    session.add(
        ContentSetupMedia(
            request_id=request_id,
            storage_key=key,
            editor_media_id=asset.id if asset else None,
            descriptor=deepcopy(descriptor),
        )
    )
    await session.flush()


async def clone_flow(
    session: AsyncSession,
    item: ContentSetupRequest,
    bot: ContentSetupBot,
    source: ContentFlow | None,
    *,
    kind: str,
    name: str,
) -> ContentSetupFlow:
    base = await snapshot(session, source.id if source else None)
    mapping = ContentSetupFlow(
        request_bot_id=bot.id,
        target_flow_id=source.id if source else None,
        name=name,
        kind=kind,
        base_snapshot=base,
        proposed_settings=base.get("scenario") or {},
        removed=not bool(base.get("steps")),
    )
    session.add(mapping)
    await session.flush()
    clone = ContentFlow(
        bot_id=bot.bot_id,
        name=f"__setup_{item.id}_{mapping.id}",
        kind=kind,
        assignment_mode=source.assignment_mode if source else "all",
        is_active=False,
        setup_request_id=item.id,
    )
    session.add(clone)
    await session.flush()
    mapping.editor_flow_id = clone.id
    draft = ContentFlowVersion(
        flow_id=clone.id,
        version=1,
        status="draft",
        author_telegram_id=int(
            await session.scalar(select(Owner.telegram_id).where(Owner.id == item.owner_id)) or 0
        ),
        first_delay_seconds=base.get("first_delay_seconds", 0),
        button_style=base.get("button_style"),
    )
    session.add(draft)
    await session.flush()
    if base.get("version_id"):
        for step in await session.scalars(
            select(ContentStep)
            .where(ContentStep.version_id == base["version_id"])
            .order_by(ContentStep.position)
        ):
            await _clone_step(session, step, draft.id, step.position)
        for step_doc in base["steps"]:
            for descriptor in step_doc["attachments"]:
                await preserve_media(session, item.id, descriptor)
    else:
        session.add(
            ContentStep(version_id=draft.id, position=0, payload={"type": "text", "text": "", "entities": []})
        )
    return mapping


def issue_invite(item: ContentSetupRequest) -> str:
    token = secrets.token_urlsafe(32)
    item.invite_hash = hashlib.sha256(token.encode()).hexdigest()
    item.invite_expires_at = datetime.now(UTC) + timedelta(days=7)
    return token


async def create_request(
    session: AsyncSession, actor: Owner, bot_ids: list[int], username: str, note: str = ""
) -> tuple[ContentSetupRequest, str]:
    username = username.strip().lstrip("@").lower()
    if (
        not re.fullmatch(r"[a-z0-9][a-z0-9_]{0,31}", username)
        or len(note) > 2000
        or not 1 <= len(set(bot_ids)) <= 100
    ):
        raise ContentValidationError(
            "Укажите username настройщика, 1–100 собственных ботов и описание до 2000 символов"
        )
    if username == (actor.username or "").lower():
        raise ContentValidationError("Выберите другого настройщика")
    await session.scalar(select(Owner.id).where(Owner.id == actor.id).with_for_update(key_share=True))
    if await session.scalar(
        select(ContentSetupRequest.id)
        .where(ContentSetupRequest.owner_id == actor.id, ContentSetupRequest.status.in_(OPEN_SETUP_STATUSES))
        .limit(1)
    ):
        raise DraftConflictError("Сначала завершите или отмените открытую исходящую заявку")
    bots = list(
        await session.scalars(
            select(ManagedBot)
            .where(
                ManagedBot.id.in_(set(bot_ids)),
                ManagedBot.owner_id == actor.id,
                ManagedBot.is_active.is_(True),
            )
            .order_by(ManagedBot.id)
            .with_for_update(key_share=True)
        )
    )
    if len(bots) != len(set(bot_ids)):
        raise ContentValidationError("Выберите только собственные подключённые боты")
    item = ContentSetupRequest(owner_id=actor.id, delegate_username=username, status="sent", note=note)
    token = issue_invite(item)
    session.add(item)
    await session.flush()
    from .flow_delivery import _legacy_welcome_flow

    for bot in bots:
        await _legacy_welcome_flow(session, bot)
        selected = ContentSetupBot(
            request_id=item.id, bot_id=bot.id, bot_name=bot.display_name or bot.username or str(bot.id)
        )
        session.add(selected)
        await session.flush()
        flows = list(
            await session.scalars(
                select(ContentFlow)
                .where(
                    ContentFlow.bot_id == bot.id,
                    ContentFlow.setup_request_id.is_(None),
                    ContentFlow.is_active.is_(True),
                )
                .order_by(ContentFlow.id)
            )
        )
        for source in flows:
            await clone_flow(session, item, selected, source, kind=source.kind, name=source.name)
        for kind, name in (("welcome", "Приветствие"), ("farewell", "Прощание")):
            if not any(flow.kind == kind for flow in flows):
                await clone_flow(session, item, selected, None, kind=kind, name=name)
    await log_event(session, item, actor, "sent", context={"bots": len(bots)})
    return item, token


async def claim_invite(
    session: AsyncSession, token: str, actor: Owner, fresh_username: str | list[str]
) -> ContentSetupRequest:
    if not 40 <= len(token) <= 64:
        raise ContentValidationError("Приглашение недействительно")
    item = await session.scalar(
        select(ContentSetupRequest)
        .where(ContentSetupRequest.invite_hash == hashlib.sha256(token.encode()).hexdigest())
        .with_for_update()
    )
    if item is None or item.status != "sent" or item.invite_expires_at <= datetime.now(UTC):
        raise ContentValidationError("Приглашение использовано, отозвано или истекло")
    names = [fresh_username] if isinstance(fresh_username, str) else fresh_username
    if item.owner_id == actor.id or item.delegate_username not in {
        name.lstrip("@").lower() for name in names
    }:
        raise PermissionError("Приглашение адресовано другому Telegram username")
    item.delegate_owner_id, item.delegate_telegram_id = actor.id, actor.telegram_id
    item.invite_hash = None
    item.status_revision += 1
    await log_event(session, item, actor, "access_granted")
    return item


async def mappings(session: AsyncSession, item: ContentSetupRequest) -> list[ContentSetupFlow]:
    return list(
        await session.scalars(
            select(ContentSetupFlow)
            .join(ContentSetupBot)
            .where(ContentSetupBot.request_id == item.id)
            .order_by(ContentSetupBot.bot_id, ContentSetupFlow.id)
        )
    )


async def comparison(session: AsyncSession, item: ContentSetupRequest) -> dict[str, Any]:
    rows = []
    for mapping in await mappings(session, item):
        frozen = mapping.result_snapshot or {}
        proposal = (
            await snapshot(session, mapping.editor_flow_id, "draft")
            if item.status in OPEN_SETUP_STATUSES
            else frozen.get("proposed")
        )
        if proposal:
            proposal = {
                **proposal,
                "name": mapping.name,
                "scenario": mapping.proposed_settings if mapping.kind == "scenario" else None,
            }
        rows.append(
            {
                "id": mapping.id,
                "name": mapping.name,
                "kind": mapping.kind,
                "removed": mapping.removed,
                "before": mapping.base_snapshot,
                "current": await snapshot(session, mapping.target_flow_id)
                if item.status in OPEN_SETUP_STATUSES
                else frozen.get("current", mapping.base_snapshot),
                "proposed": proposal,
            }
        )
    bots = (
        list(
            await session.execute(
                select(
                    ContentSetupBot.bot_id,
                    ManagedBot.owner_id,
                    ManagedBot.is_active,
                    ManagedBot.token_ciphertext,
                )
                .outerjoin(ManagedBot, ManagedBot.id == ContentSetupBot.bot_id)
                .where(ContentSetupBot.request_id == item.id)
                .order_by(ContentSetupBot.bot_id)
            )
        )
        if item.status in OPEN_SETUP_STATUSES
        else []
    )
    # Token identities participate only in the opaque conflict digest, never in the response.
    live = request_digest({"flows": [row["current"] for row in rows], "bots": [list(row) for row in bots]})
    package = request_digest(
        {
            "revision": item.package_revision,
            "flows": [{k: row[k] for k in ("id", "name", "kind", "removed", "proposed")} for row in rows],
        }
    )
    return {
        "flows": rows,
        "live_hash": live,
        "package_hash": package,
        "package_revision": item.package_revision,
    }


async def validate_package(session: AsyncSession, item: ContentSetupRequest, *, rights: bool = False) -> None:
    from .content_compiler import AttachmentSpec, compile_step
    from .content_service import _validate_flow_limits, owner_flow_attachment_limit, owner_flow_step_limit
    from .rich_text import validate_rich_text
    from .scenario_service import rights_error, validate_channel

    active = [m for m in await mappings(session, item) if not m.removed]
    if not active:
        raise ContentValidationError("Добавьте хотя бы одну цепочку")
    slots: set[tuple[Any, ...]] = set()
    for mapping in active:
        flow = await session.get(ContentFlow, mapping.editor_flow_id)
        if flow is None:
            raise ContentValidationError("Черновик недоступен")
        data = await snapshot(session, flow.id, "draft")
        steps = data["steps"]
        _validate_flow_limits(
            len(steps),
            sum(len(s["attachments"]) for s in steps),
            max_steps=await owner_flow_step_limit(session, item.owner_id, mapping.kind),
            max_attachments=await owner_flow_attachment_limit(session, item.owner_id),
        )
        if not steps:
            raise ContentValidationError("Пустую цепочку сдавать нельзя")
        for step in steps:
            operations = compile_step(step["payload"], [AttachmentSpec(**a) for a in step["attachments"]])
            if not operations or any(
                op.operation_type == "text" and not str(op.payload.get("text", "")).strip()
                for op in operations
            ):
                raise ContentValidationError("Заполните все сообщения или исключите пустую цепочку")
            for operation in operations:
                validate_rich_text(operation.payload)
        if mapping.kind == "scenario":
            values = mapping.proposed_settings
            channel = await validate_channel(
                session, flow.bot_id, values.get("trigger", ""), values.get("channel_id")
            )
            slot = (flow.bot_id, values["trigger"], channel)
            if slot in slots:
                raise ContentValidationError("Для события и канала допускается один сценарий")
            slots.add(slot)
            if rights and values.get("enabled"):
                cfg = FlowScenario(bot_id=flow.bot_id, flow_id=flow.id, **values)
                issue = await rights_error(session, cfg)
                if issue:
                    raise ContentValidationError(issue)


async def action(
    session: AsyncSession,
    item: ContentSetupRequest,
    actor: Owner,
    name: str,
    expected_revision: int,
    *,
    comment: str = "",
) -> str | None:
    check_revision(item, expected_revision)
    if len(comment) > 2000:
        raise ContentValidationError("Комментарий — до 2000 символов")
    token = None
    if name == "comment":
        if item.status not in OPEN_SETUP_STATUSES:
            raise ContentValidationError("Заявка закрыта")
        if not comment.strip():
            raise ContentValidationError("Напишите комментарий")
    elif name == "reissue":
        require_role(item, actor, "owner")
        if item.status != "sent" or item.delegate_telegram_id is not None:
            raise ContentValidationError(
                "Доступ уже закреплён. Для другого настройщика создайте новую заявку"
            )
        token = issue_invite(item)
    elif name == "take":
        require_role(item, actor, "delegate")
        if item.status != "sent" or item.delegate_telegram_id is None:
            raise ContentValidationError("Заявка уже принята или закрыта")
        item.status = "accepted"
    elif name == "start":
        require_role(item, actor, "delegate")
        if item.status != "accepted":
            raise ContentValidationError("Заявку уже начали или закрыли")
        item.status = "in_work"
    elif name == "submit":
        require_role(item, actor, "delegate")
        if item.status != "in_work":
            raise ContentValidationError("Сдача доступна только из работы")
        await validate_package(session, item)
        item.status, item.submitted_package_revision = "awaiting_owner", item.package_revision
        item.submitted_at = datetime.now(UTC)
    elif name == "return":
        require_role(item, actor, "owner")
        if item.status != "awaiting_owner":
            raise ContentValidationError("Возврат доступен только для сданного пакета")
        item.status = "in_work"
        item.package_revision += 1
    elif name == "cancel":
        if item.status not in OPEN_SETUP_STATUSES:
            raise ContentValidationError("Заявка уже закрыта")
        for mapping in await mappings(session, item):
            mapping.result_snapshot = {
                "proposed": await snapshot(session, mapping.editor_flow_id, "draft"),
                "current": await snapshot(session, mapping.target_flow_id),
            }
        item.status = "cancelled_by_owner" if actor.id == item.owner_id else "cancelled_by_configurer"
        item.invite_hash, item.closed_at = None, datetime.now(UTC)
    else:
        raise ContentValidationError("Неизвестное действие")
    item.status_revision += 1
    item.review_hash = item.review_live_hash = None
    item.review_package_revision = None
    context: dict[str, Any] = {"status": item.status, "revision": item.package_revision}
    if name == "submit":
        data = await comparison(session, item)
        context["live_hash"] = data["live_hash"]
        context["changed_since_start"] = [
            {"flow": row["id"], "version_id": row["current"].get("version_id")}
            for row in data["flows"]
            if row["before"] != row["current"]
        ]
    await log_event(session, item, actor, name, comment=comment, context=context)
    if name == "cancel":
        await log_event(session, item, actor, "access_revoked", context={"reason": item.status})
    return token


async def review(
    session: AsyncSession, item: ContentSetupRequest, actor: Owner, expected_revision: int
) -> dict[str, Any]:
    require_role(item, actor, "owner")
    check_revision(item, expected_revision)
    if item.status != "awaiting_owner":
        raise ContentValidationError("Настройщик ещё не сдал пакет")
    data = await comparison(session, item)
    item.review_hash, item.review_live_hash = data["package_hash"], data["live_hash"]
    item.review_package_revision = item.package_revision
    await log_event(session, item, actor, "reviewed", context={"revision": item.package_revision})
    return data


async def accept_package(
    session: AsyncSession,
    item: ContentSetupRequest,
    actor: Owner,
    expected_revision: int,
    review_hash: str,
    *,
    checked_live_hash: str,
    comment: str = "",
) -> None:
    if owner_transaction.get() is not session:
        raise RuntimeError("Package publication requires one shared transaction")
    require_role(item, actor, "owner")
    check_revision(item, expected_revision)
    if item.status != "awaiting_owner" or item.submitted_package_revision != item.package_revision:
        raise DraftConflictError("Пакет не готов к принятию")
    bot_ids = list(
        await session.scalars(
            select(ContentSetupBot.bot_id)
            .where(ContentSetupBot.request_id == item.id)
            .order_by(ContentSetupBot.bot_id)
        )
    )
    bots = list(
        await session.scalars(
            select(ManagedBot)
            .where(
                ManagedBot.id.in_(bot_ids),
                ManagedBot.owner_id == item.owner_id,
                ManagedBot.is_active.is_(True),
            )
            .order_by(ManagedBot.id)
            .with_for_update(key_share=True)
        )
    )
    if len(bots) != len(bot_ids):
        raise DraftConflictError("Подключение ботов изменилось. Обновите сравнение")
    data = await comparison(session, item)
    if (
        item.review_hash != review_hash
        or review_hash != data["package_hash"]
        or item.review_live_hash != data["live_hash"]
        or checked_live_hash != data["live_hash"]
        or item.review_package_revision != item.package_revision
    ):
        raise DraftConflictError("Содержимое изменилось после сравнения. Просмотрите и примите новую версию")
    scope_token = content_setup_scope.set(
        await setup_scope(
            session, item, actor_owner_id=actor.id, actor_telegram_id=actor.telegram_id, role="publish"
        )
    )
    try:
        rows = await mappings(session, item)
        # Release all old unique trigger slots before assigning the reviewed package.
        target_ids = [m.target_flow_id for m in rows if m.kind == "scenario" and m.target_flow_id is not None]
        await session.execute(delete(FlowScenario).where(FlowScenario.flow_id.in_(target_ids)))
        for mapping in rows:
            mapping.result_snapshot = {
                "proposed": await snapshot(session, mapping.editor_flow_id, "draft"),
                "current": await snapshot(session, mapping.target_flow_id),
            }
            target = (
                await session.get(ContentFlow, mapping.target_flow_id) if mapping.target_flow_id else None
            )
            if mapping.removed:
                if target and mapping.kind == "scenario":
                    target.is_active = False
                continue
            clone = await session.get(ContentFlow, mapping.editor_flow_id)
            assert clone is not None
            version = await session.scalar(
                select(ContentFlowVersion).where(
                    ContentFlowVersion.flow_id == clone.id, ContentFlowVersion.status == "draft"
                )
            )
            assert version is not None
            await publish_draft(session, item.owner_id, version.id, activate_trigger=False)
            if target:
                number = (
                    int(
                        await session.scalar(
                            select(func.max(ContentFlowVersion.version)).where(
                                ContentFlowVersion.flow_id == target.id
                            )
                        )
                        or 0
                    )
                    + 1
                )
                await session.execute(
                    update(ContentFlowVersion)
                    .where(ContentFlowVersion.flow_id == target.id, ContentFlowVersion.status == "published")
                    .values(status="archived")
                )
                await session.execute(
                    update(ContentFlowVersion)
                    .where(ContentFlowVersion.flow_id == target.id, ContentFlowVersion.status == "draft")
                    .values(publish_conflict=True)
                )
                await session.flush()
                version.flow_id, version.version = target.id, number
                target.name, target.is_active = mapping.name, True
            else:
                target = clone
                target.setup_request_id, target.is_active, target.name = None, True, mapping.name
                mapping.target_flow_id = target.id
                mapping.editor_flow_id = None
            if mapping.kind == "scenario":
                session.add(
                    FlowScenario(bot_id=target.bot_id, flow_id=target.id, **mapping.proposed_settings)
                )
            await session.flush()
        item.status, item.closed_at, item.invite_hash = "published", datetime.now(UTC), None
        item.status_revision += 1
        await log_event(
            session,
            item,
            actor,
            "published",
            comment=comment,
            context={"revision": item.package_revision, "bots": len(bots)},
        )
        await log_event(session, item, actor, "access_revoked", context={"reason": "published"})
    finally:
        content_setup_scope.reset(scope_token)


async def add_scenario_proposal(
    session: AsyncSession, item: ContentSetupRequest, actor: Owner, bot_id: int, values: dict[str, Any]
) -> ContentSetupFlow:
    require_role(item, actor, "delegate")
    if item.status != "in_work":
        raise ContentValidationError("Заявка не в работе")
    bot = await session.scalar(
        select(ContentSetupBot).where(ContentSetupBot.request_id == item.id, ContentSetupBot.bot_id == bot_id)
    )
    if bot is None:
        raise LookupError("Бот не входит в заявку")
    from .scenario_service import validate_channel

    await validate_channel(session, bot_id, values["trigger"], values.get("channel_id"))
    row = await clone_flow(session, item, bot, None, kind="scenario", name=values["name"].strip())
    row.proposed_settings = {key: values[key] for key in SCENARIO_FIELDS}
    item.package_revision += 1
    await log_event(session, item, actor, "scenario_added", context={"flow": row.id})
    return row


async def prune_setup_requests(session: AsyncSession, now: datetime, *, limit: int = 100) -> int:
    # Short locked batches keep closed payloads 30d and compact access/status history 90d.
    items = list(
        await session.scalars(
            select(ContentSetupRequest)
            .where(
                ContentSetupRequest.closed_at < now - timedelta(days=30),
                or_(
                    ContentSetupRequest.payload_purged_at.is_(None),
                    ContentSetupRequest.closed_at < now - timedelta(days=90),
                ),
            )
            .order_by(ContentSetupRequest.closed_at)
            .limit(min(limit, 100))
            .with_for_update(skip_locked=True)
        )
    )
    for item in items:
        if item.closed_at and item.closed_at < now - timedelta(days=90):
            await session.delete(item)
            continue
        await session.execute(
            delete(ContentFlow).where(
                ContentFlow.setup_request_id == item.id, ContentFlow.is_active.is_(False)
            )
        )
        await session.execute(
            delete(ContentSetupFlow).where(
                ContentSetupFlow.request_bot_id.in_(
                    select(ContentSetupBot.id).where(ContentSetupBot.request_id == item.id)
                )
            )
        )
        await session.execute(delete(ContentSetupMedia).where(ContentSetupMedia.request_id == item.id))
        await session.execute(
            delete(ContentSetupEvent).where(
                ContentSetupEvent.request_id == item.id,
                ContentSetupEvent.kind.in_(
                    ["comment", "saved", "flow_changed", "reviewed", "scenario_added"]
                ),
            )
        )
        await session.execute(
            update(ContentSetupEvent).where(ContentSetupEvent.request_id == item.id).values(comment="")
        )
        item.note, item.payload_purged_at = "", now
    return len(items)
