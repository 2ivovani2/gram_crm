from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, exists, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from .advertising import ad_operation_condition, choose_ad, mark_ad_operation
from .audience import build_subscribe_token
from .commercial import access_for_owner
from .config import get_settings
from .content_compiler import AttachmentSpec, CompiledOperation, compile_step
from .content_service import flow_attachment_limit, flow_step_limit, flow_timeline_seconds
from .metrics import JOIN_REQUEST_GREETINGS
from .models import (
    AdImpression,
    Channel,
    Contact,
    ContentAttachment,
    ContentFlow,
    ContentFlowVersion,
    ContentKeyboard,
    ContentKeyboardButton,
    ContentStep,
    DeliveryOperation,
    FlowChannelAssignment,
    FlowDelivery,
    FlowReceipt,
    ManagedBot,
    WelcomeMedia,
    WelcomeMessageVersion,
)
from .telegram_errors import CLIENT_FAILURES, count_delivery_failure, log_delivery_failure


@dataclass(frozen=True)
class OperationContext:
    operation: DeliveryOperation
    delivery: FlowDelivery
    bot: ManagedBot
    channel: Channel | None
    contact: Contact
    is_ad: bool = False

    @property
    def target_chat_id(self) -> int:
        return int(self.delivery.target_chat_id or self.contact.telegram_id)

    @property
    def target_expired(self) -> bool:
        expires_at = self.delivery.target_expires_at
        return expires_at is not None and expires_at <= datetime.now(UTC)


async def effective_delivery_steps(
    session: AsyncSession, *, owner_id: int, kind: str, steps: list[ContentStep]
) -> list[ContentStep]:
    """Freeze the current entitlement when a new delivery is scheduled."""
    if len(steps) <= 5:
        return steps
    access = await access_for_owner(session, owner_id)
    return steps[:flow_step_limit(kind, access.plan_slug)]


def limit_delivery_media(
    operations: list[CompiledOperation], remaining: int,
) -> tuple[list[CompiledOperation], int]:
    """Freeze the first entitled files while keeping captions and buttons deliverable."""
    result: list[CompiledOperation] = []
    for operation in operations:
        if not operation.media:
            result.append(operation)
            continue
        kept = operation.media[:remaining]
        omitted = operation.media[remaining:]
        remaining -= len(kept)
        if kept:
            if len(kept) == len(operation.media):
                result.append(operation)
            elif len(kept) == 1:
                media = kept[0]
                result.append(CompiledOperation(
                    str(media["media_type"]),
                    {**(media.get("payload") or {}), **({"keyboard": operation.payload["keyboard"]}
                     if "keyboard" in operation.payload else {})},
                    kept,
                ))
            else:
                result.append(CompiledOperation("media_group", dict(operation.payload), kept))
        for media in omitted:
            payload = media.get("payload") or {}
            caption = payload.get("caption") or payload.get("text")
            if caption:
                result.append(CompiledOperation("text", {
                    "type": "text", "text": caption,
                    "entities": payload.get("caption_entities") or payload.get("entities") or [],
                }, []))
        if not kept and "keyboard" in operation.payload:
            if result:
                last = result[-1]
                result[-1] = CompiledOperation(
                    last.operation_type, {**last.payload, "keyboard": operation.payload["keyboard"]}, last.media,
                )
            else:
                result.append(CompiledOperation("text", {
                    "type": "text", "text": "Ссылки к сообщению",
                    "keyboard": operation.payload["keyboard"],
                }, []))
    return result, remaining


def should_reuse_recent_welcome_delivery(*, kind: str, target_chat_id: int | None) -> bool:
    """Return whether the five-minute membership dedupe should be applied.

    A join-request delivery targets Telegram's short-lived ``user_chat_id`` and
    must never reuse a delivery created for an earlier membership event. The
    unique event key remains responsible for replay protection of the request
    itself. A subsequent ``chat_member`` update has no temporary target and may
    reuse the request delivery, preventing a second welcome chain.
    """

    return kind == "welcome" and target_chat_id is None


async def keyboard_payload(session: AsyncSession, step_id: int) -> dict[str, Any] | None:
    return (await keyboard_payloads(session, [step_id])).get(step_id)


async def keyboard_payloads(
    session: AsyncSession, step_ids: list[int],
) -> dict[int, dict[str, Any]]:
    if not step_ids:
        return {}
    records = await session.execute(select(
        ContentKeyboard, ContentKeyboardButton, ManagedBot.username, ManagedBot.path_secret, ContentFlowVersion.button_style
    )
        .join(ContentStep, ContentStep.id == ContentKeyboard.step_id)
        .join(ContentFlowVersion, ContentFlowVersion.id == ContentStep.version_id)
        .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
        .join(ManagedBot, ManagedBot.id == ContentFlow.bot_id)
        .outerjoin(ContentKeyboardButton, ContentKeyboardButton.keyboard_id == ContentKeyboard.id)
        .where(ContentKeyboard.step_id.in_(step_ids))
        .order_by(ContentKeyboard.step_id, ContentKeyboardButton.row,
                  ContentKeyboardButton.position, ContentKeyboardButton.id))
    result: dict[int, dict[str, Any]] = {}
    for keyboard, button, bot_username, path_secret, chain_style in records:
        payload = result.setdefault(keyboard.step_id, {
            "kind": keyboard.kind, "settings": keyboard.settings, "rows": [],
        })
        if button is None:
            continue
        rows = payload["rows"]
        while len(rows) <= button.row:
            rows.append([])
        rows[button.row].append(
            {
                "text": button.text,
                "action_type": "url" if button.action_type == "subscribe" else button.action_type,
                "value": (
                    f"https://t.me/{bot_username}?start={build_subscribe_token(keyboard.step_id, 0, path_secret)}"
                    if button.action_type == "subscribe" else button.value
                ),
                "style": chain_style or button.style,
            }
        )
    return result


async def compile_step_operations(
    session: AsyncSession, steps: list[ContentStep],
) -> dict[int, list[CompiledOperation]]:
    """Read versioned media and buttons once for the whole delivery snapshot."""
    if not steps:
        return {}
    step_ids = [step.id for step in steps]
    attachments: dict[int, list[AttachmentSpec]] = {step_id: [] for step_id in step_ids}
    for item in await session.scalars(select(ContentAttachment)
        .where(ContentAttachment.step_id.in_(step_ids))
        .order_by(ContentAttachment.step_id, ContentAttachment.position, ContentAttachment.id)):
        attachments[item.step_id].append(AttachmentSpec(
            media_type=item.media_type, storage_key=item.storage_key,
            original_name=item.original_name, mime_type=item.mime_type,
            size=item.size, payload=item.payload,
        ))
    keyboards = await keyboard_payloads(session, step_ids)
    return {step.id: compile_step(step.payload, attachments[step.id], keyboards.get(step.id))
            for step in steps}


async def compile_preview_operations(
    session: AsyncSession, steps: list[ContentStep]
) -> list[CompiledOperation]:
    """Compile a draft through the exact same path used by production delivery."""
    compiled = await compile_step_operations(session, steps)
    return [operation for step in steps for operation in compiled[step.id]]


async def _legacy_welcome_flow(session: AsyncSession, bot: ManagedBot) -> tuple[ContentFlow, ContentFlowVersion] | None:
    """New legacy-only greetings enter the same operation queue; old jobs stay untouched."""
    await session.execute(select(ManagedBot.id).where(ManagedBot.id == bot.id).with_for_update(read=True))
    # Serialize lazy adoption without upgrading the shared ownership fence.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                          {"key": f"legacy-welcome:{bot.id}"})
    existing = (await session.execute(select(ContentFlow, ContentFlowVersion)
        .join(ContentFlowVersion, ContentFlowVersion.flow_id == ContentFlow.id)
        .where(ContentFlow.bot_id == bot.id, ContentFlow.kind == "welcome",
               ContentFlow.is_active.is_(True), ContentFlow.assignment_mode == "all",
               ContentFlow.setup_request_id.is_(None), ContentFlowVersion.legacy_version_id.is_not(None),
               ContentFlowVersion.status == "published").limit(1))).one_or_none()
    if existing is not None:
        return existing[0], existing[1]
    if await session.scalar(select(ContentFlow.id).where(ContentFlow.bot_id == bot.id,
            ContentFlow.kind == "welcome", ContentFlow.setup_request_id.is_(None)).limit(1)) is not None:
        return None
    legacy = await session.scalar(select(WelcomeMessageVersion).where(
        WelcomeMessageVersion.bot_id == bot.id, WelcomeMessageVersion.is_active.is_(True)))
    if legacy is None:
        return None
    flow = ContentFlow(bot_id=bot.id, name="Приветствие", kind="welcome", assignment_mode="all", is_active=True)
    session.add(flow)
    await session.flush()
    version = ContentFlowVersion(flow_id=flow.id, version=1, status="published",
        author_telegram_id=legacy.author_telegram_id, legacy_version_id=legacy.id,
        first_delay_seconds=bot.welcome_delay_seconds, published_at=datetime.now(UTC))
    session.add(version)
    await session.flush()
    step = ContentStep(version_id=version.id, position=0, payload=legacy.payload, delay_after_seconds=0)
    session.add(step)
    await session.flush()
    media = list(await session.scalars(select(WelcomeMedia).where(
        WelcomeMedia.version_id == legacy.id).order_by(WelcomeMedia.position)))
    session.add_all([ContentAttachment(step_id=step.id, position=i, media_type=item.media_type,
        storage_key=item.storage_key, original_name=item.original_name, mime_type=item.mime_type,
        size=item.size, payload={}) for i, item in enumerate(media)])
    await session.flush()
    return flow, version


async def schedule_content_flow(
    session: AsyncSession,
    *,
    bot: ManagedBot,
    channel_id: int | None,
    contact_id: int,
    event_key: str,
    kind: str = "welcome",
    target_chat_id: int | None = None,
    target_expires_at: datetime | None = None,
    max_timeline_seconds: int | None = None,
    selected_version_id: int | None = None,
) -> int | None:
    if channel_id is None:
        if kind != "scenario" or selected_version_id is None:
            return None
    elif not await session.scalar(select(Channel.id).where(
        Channel.id == channel_id, Channel.bot_id == bot.id,
        Channel.is_active.is_(True), Channel.connection_enabled.is_(True),
    )):
        return None
    # Serialize replay with atomic receipt creation/raw-history removal.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                          {"key": "flow:" + str(bot.id) + ":" + event_key})
    prior = await session.scalar(select(FlowReceipt.source_id).where(
        FlowReceipt.bot_id == bot.id, FlowReceipt.event_key == event_key,
        FlowReceipt.expires_at > datetime.now(UTC),
    ))
    if prior is not None:
        # Archived IDs cannot be attached to a new JoinRequest/Activation FK.
        return None
    assignment_exists = exists(
        select(FlowChannelAssignment.id).where(
            FlowChannelAssignment.flow_id == ContentFlow.id,
            FlowChannelAssignment.channel_id == channel_id,
        )
    )
    row = (
        await session.execute(
            select(ContentFlow, ContentFlowVersion)
            .join(
                ContentFlowVersion,
                and_(
                    ContentFlowVersion.flow_id == ContentFlow.id,
                    ContentFlowVersion.status == "published",
                ),
            )
            .where(
                ContentFlow.bot_id == bot.id,
                ContentFlow.kind == kind,
                ContentFlow.is_active.is_(True),
                or_(ContentFlow.assignment_mode == "all", assignment_exists),
            )
            .order_by(
                ContentFlowVersion.published_at.desc().nulls_last(),
                (ContentFlow.assignment_mode == "selected").desc(),
                ContentFlow.id,
            )
            .limit(1)
        )
    ).one_or_none()
    if selected_version_id is not None:
        row = (await session.execute(select(ContentFlow, ContentFlowVersion)
            .join(ContentFlowVersion, ContentFlowVersion.flow_id == ContentFlow.id)
            .where(ContentFlow.bot_id == bot.id, ContentFlow.kind == "scenario",
                ContentFlow.is_active.is_(True), ContentFlowVersion.id == selected_version_id,
                ContentFlowVersion.status == "published"))).one_or_none()
        if row is None:
            return None
    if kind == "welcome" and get_settings().flow_scenarios_enabled:
        from .models import FlowExecutionState
        current = await session.get(FlowExecutionState, (bot.id, contact_id))
        if current is not None and current.phase == "running" and current.active_delivery_id is not None:
            from .models import FlowScenario
            enabled = await session.scalar(select(FlowScenario.id).join(ContentFlowVersion,
                ContentFlowVersion.flow_id == FlowScenario.flow_id).join(FlowDelivery,
                FlowDelivery.version_id == ContentFlowVersion.id).where(
                FlowDelivery.id == current.active_delivery_id, FlowScenario.enabled.is_(True)))
            active_kind = await session.scalar(select(ContentFlow.kind).join(ContentFlowVersion).join(
                FlowDelivery, FlowDelivery.version_id == ContentFlowVersion.id).where(FlowDelivery.id == current.active_delivery_id))
            if active_kind != "scenario" or enabled is not None:
                return current.active_delivery_id
    if row is None:
        legacy_flow = await _legacy_welcome_flow(session, bot) if kind == "welcome" else None
        if legacy_flow is None:
            return None
        _flow, version = legacy_flow
    else:
        _flow, version = row
    steps = list(
        (
            await session.scalars(
                select(ContentStep)
                .where(ContentStep.version_id == version.id)
                .order_by(ContentStep.position, ContentStep.id)
            )
        ).all()
    )
    steps = await effective_delivery_steps(session, owner_id=bot.owner_id, kind=kind, steps=steps)
    access = await access_for_owner(session, bot.owner_id)
    remaining_media = flow_attachment_limit(access.plan_slug)
    if max_timeline_seconds is not None:
        # A long chain must not replace the whole greeting with an activation prompt.
        elapsed = int(version.first_delay_seconds)
        bounded_steps = []
        for step in steps:
            if elapsed > max_timeline_seconds:
                break
            bounded_steps.append(step)
            elapsed += step.delay_after_seconds
        steps = bounded_steps
        if not steps:
            return None
    if target_chat_id is not None and (
        target_expires_at is None or target_expires_at <= datetime.now(UTC)
    ):
        return None
    recent = None
    if should_reuse_recent_welcome_delivery(kind=kind, target_chat_id=target_chat_id):
        recent = await session.scalar(
            select(FlowDelivery.id)
            .join(ContentFlowVersion, ContentFlowVersion.id == FlowDelivery.version_id)
            .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
            .where(
                FlowDelivery.bot_id == bot.id,
                FlowDelivery.channel_id == channel_id,
                FlowDelivery.contact_id == contact_id,
                FlowDelivery.version_id == version.id,
                FlowDelivery.created_at >= datetime.now(UTC) - timedelta(minutes=5),
                FlowDelivery.status != "cancelled",
                ContentFlow.kind == kind,
            )
            .limit(1)
        )
    if recent is not None:
        return int(recent)
    delivery_id = await session.scalar(
        insert(FlowDelivery)
        .values(
            bot_id=bot.id,
            channel_id=channel_id,
            contact_id=contact_id,
            version_id=version.id,
            event_key=event_key,
            target_chat_id=target_chat_id,
            target_expires_at=target_expires_at,
            status="scheduled",
        )
        .on_conflict_do_nothing(constraint="uq_flow_delivery_bot_event")
        .returning(FlowDelivery.id)
    )
    if delivery_id is None:
        existing = await session.scalar(
            select(FlowDelivery.id).where(
                FlowDelivery.bot_id == bot.id,
                FlowDelivery.event_key == event_key,
            )
        )
        return int(existing) if existing is not None else None
    if kind in {"welcome", "farewell"} and target_chat_id is None:
        contact = await session.get(Contact, contact_id)
        if contact is None or not contact.bot_started:
            await session.execute(
                update(FlowDelivery)
                .where(FlowDelivery.id == delivery_id)
                .values(status="unreachable", completed_at=datetime.now(UTC))
            )
            return int(delivery_id)
    due_at = datetime.now(UTC) + timedelta(seconds=version.first_delay_seconds)
    previous_operation_id: int | None = None
    operation_position = 0
    compiled_steps = await compile_step_operations(session, steps)
    for step_index, step in enumerate(steps):
        compiled = compiled_steps[step.id]
        compiled, remaining_media = limit_delivery_media(compiled, remaining_media)
        for item in compiled:
            operation = DeliveryOperation(
                flow_delivery_id=delivery_id,
                step_id=step.id,
                depends_on_operation_id=previous_operation_id,
                position=operation_position,
                operation_type=item.operation_type,
                payload=item.payload,
                media=item.media,
                status="scheduled",
                due_at=due_at,
            )
            session.add(operation)
            await session.flush()
            previous_operation_id = operation.id
            operation_position += 1
        if step_index < len(steps) - 1:
            due_at += timedelta(seconds=step.delay_after_seconds)
    if operation_position == 0:
        await session.execute(
            update(FlowDelivery)
            .where(FlowDelivery.id == delivery_id)
            .values(status="failed", completed_at=datetime.now(UTC))
        )
    elif kind == "welcome" and channel_id is not None:
        scheduled_ad = await choose_ad(
            session,
            owner_id=bot.owner_id,
            bot_id=bot.id,
            channel_id=channel_id,
            contact_id=contact_id,
            flow_delivery_id=delivery_id,
            public_service_base_url=get_settings().public_service_base_url,
        )
        if scheduled_ad is not None:
            for ad_index, item in enumerate(scheduled_ad.operations):
                operation = DeliveryOperation(
                    flow_delivery_id=delivery_id,
                    step_id=steps[-1].id,
                    depends_on_operation_id=previous_operation_id,
                    position=operation_position,
                    operation_type=item.operation_type,
                    payload={**item.payload, "after_welcome_delay_seconds": scheduled_ad.delay_seconds}
                        if ad_index == 0 else item.payload,
                    media=item.media,
                    status="scheduled",
                    due_at=due_at,
                )
                session.add(operation)
                await session.flush()
                if scheduled_ad.impression.operation_id is None:
                    scheduled_ad.impression.operation_id = operation.id
                previous_operation_id = operation.id
                operation_position += 1
    if kind in {"welcome", "farewell"} and channel_id is not None and target_chat_id is None:
        from .scenarios import bind_main_delivery
        await bind_main_delivery(session, bot, channel_id, contact_id, int(delivery_id))
    return int(delivery_id)


async def assigned_content_flow_timeline(
    session: AsyncSession,
    *,
    bot_id: int,
    channel_id: int,
    kind: str = "welcome",
) -> int | None:
    """Return the selected published flow timeline without creating a delivery."""
    assignment_exists = exists(
        select(FlowChannelAssignment.id).where(
            FlowChannelAssignment.flow_id == ContentFlow.id,
            FlowChannelAssignment.channel_id == channel_id,
        )
    )
    version = await session.scalar(
        select(ContentFlowVersion)
        .join(ContentFlow, ContentFlowVersion.flow_id == ContentFlow.id)
        .where(
            ContentFlow.bot_id == bot_id,
            ContentFlow.kind == kind,
            ContentFlow.is_active.is_(True),
            ContentFlowVersion.status == "published",
            or_(ContentFlow.assignment_mode == "all", assignment_exists),
        )
        .order_by(ContentFlowVersion.published_at.desc().nulls_last(),
                  (ContentFlow.assignment_mode == "selected").desc(), ContentFlow.id)
        .limit(1)
    )
    if version is None:
        return None
    steps = list(
        (
            await session.scalars(
                select(ContentStep)
                .where(ContentStep.version_id == version.id)
                .order_by(ContentStep.position, ContentStep.id)
            )
        ).all()
    )
    bot_owner_id = await session.scalar(select(ManagedBot.owner_id).where(ManagedBot.id == bot_id))
    if bot_owner_id is None:
        return None
    steps = await effective_delivery_steps(session, owner_id=bot_owner_id, kind=kind, steps=steps)
    return flow_timeline_seconds(version, steps)


async def claim_operation_batch(
    session: AsyncSession, *, worker_id: str, limit: int, lease_seconds: int
) -> list[DeliveryOperation]:
    now = datetime.now(UTC)
    dependency = aliased(DeliveryOperation)
    # A correlated PK lookup prevents the planner from hashing all historical
    # dependency rows when only a small slice of operations is actionable.
    dependency_status = (select(dependency.status)
        .where(dependency.id == DeliveryOperation.depends_on_operation_id)
        .correlate(DeliveryOperation).limit(1).scalar_subquery())
    eligible = or_(
        and_(DeliveryOperation.status.in_(("scheduled", "retry")), DeliveryOperation.due_at <= now,
            or_(DeliveryOperation.depends_on_operation_id.is_(None), dependency_status == "sent")),
        and_(DeliveryOperation.status == "processing", DeliveryOperation.lease_expires_at < now),
    )
    async with session.begin():
        expiring_priority = case((FlowDelivery.target_expires_at.is_not(None), 0), else_=1)
        runnable = (
            select(
                DeliveryOperation.id,
                FlowDelivery.bot_id,
                expiring_priority.label("expiring_priority"),
                FlowDelivery.target_expires_at.label("target_expires_at"),
                func.row_number()
                .over(
                    partition_by=FlowDelivery.bot_id,
                    order_by=(
                        expiring_priority,
                        FlowDelivery.target_expires_at.asc().nulls_last(),
                        DeliveryOperation.due_at,
                        DeliveryOperation.id,
                    ),
                )
                .label("bot_rank"),
            )
            .join(FlowDelivery, FlowDelivery.id == DeliveryOperation.flow_delivery_id)
            .where(eligible)
            .subquery()
        )
        operations = list(
            (
                await session.scalars(
                    select(DeliveryOperation)
                    .join(runnable, runnable.c.id == DeliveryOperation.id)
                    # A rival may commit a lease after the ranking snapshot,
                    # but before LockRows. EvalPlanQual must recheck eligibility
                    # on the actual locked row, not only its frozen rank/id.
                    .where(runnable.c.bot_rank <= 3, eligible)
                    .order_by(
                        runnable.c.expiring_priority,
                        runnable.c.target_expires_at.asc().nulls_last(),
                        DeliveryOperation.due_at,
                        DeliveryOperation.id,
                    )
                    .limit(limit)
                    .with_for_update(of=DeliveryOperation, skip_locked=True)
                )
            ).all()
        )
        lease_until = now + timedelta(seconds=lease_seconds)
        for operation in operations:
            operation.status = "processing"
            operation.lease_owner = worker_id
            operation.lease_expires_at = lease_until
            operation.attempts += 1
        if operations:
            # Flush the claimed leases as one batch; a flow UPDATE inside this
            # loop forces an operation flush and a round trip for every item.
            await session.execute(
                update(FlowDelivery)
                .where(
                    FlowDelivery.id.in_({operation.flow_delivery_id for operation in operations}),
                    FlowDelivery.status == "scheduled",
                )
                .values(status="processing")
            )
    return operations


async def load_operation_context(session: AsyncSession, operation_id: int) -> OperationContext | None:
    row = (await session.execute(select(DeliveryOperation, FlowDelivery, ManagedBot, Channel, Contact, AdImpression.id.is_not(None))
        .join(FlowDelivery, FlowDelivery.id == DeliveryOperation.flow_delivery_id)
        .join(ManagedBot, ManagedBot.id == FlowDelivery.bot_id)
        .outerjoin(Channel, Channel.id == FlowDelivery.channel_id)
        .join(Contact, Contact.id == FlowDelivery.contact_id)
        .outerjoin(AdImpression, ad_operation_condition())
        .where(DeliveryOperation.id == operation_id))).tuples().one_or_none()
    return OperationContext(*row) if row is not None else None


async def defer_operation(
    session: AsyncSession,
    operation_id: int,
    worker_id: str,
    *,
    delay_seconds: int,
    error: str,
) -> None:
    await session.execute(
        update(DeliveryOperation)
        .where(
            DeliveryOperation.id == operation_id,
            DeliveryOperation.lease_owner == worker_id,
        )
        .values(
            status="retry",
            due_at=datetime.now(UTC) + timedelta(seconds=max(1, delay_seconds)),
            lease_owner=None,
            lease_expires_at=None,
            error=error[:500],
        )
    )
    await session.commit()


async def finish_operation(
    session: AsyncSession,
    operation_id: int,
    worker_id: str,
    *,
    success: bool,
    error: str = "",
    next_due_at: datetime | None = None,
) -> str | None:
    operation = await session.scalar(
        select(DeliveryOperation)
        .where(
            DeliveryOperation.id == operation_id,
            DeliveryOperation.lease_owner == worker_id,
        )
        .with_for_update()
    )
    if operation is None:
        return None
    operation.status = "sent" if success else "failed"
    operation.sent_at = datetime.now(UTC) if success else None
    operation.lease_owner = None
    operation.lease_expires_at = None
    operation.error = error[:500]
    await mark_ad_operation(
        session,
        operation.id,
        status="sent" if success else "failed",
        error=error,
    )
    await session.flush()
    if success:
        assert operation.sent_at is not None
        # Freeze the interval in the queued operation, then start it when the
        # final client operation succeeds (including any client retries).
        successor = await session.scalar(select(DeliveryOperation).where(
            DeliveryOperation.depends_on_operation_id == operation.id,
            DeliveryOperation.status.in_(("scheduled", "retry")),
            DeliveryOperation.payload.has_key("after_welcome_delay_seconds"),
        ).with_for_update())
        if successor is not None:
            successor.due_at = max(
                operation.sent_at + timedelta(seconds=int(successor.payload["after_welcome_delay_seconds"])),
                next_due_at or operation.sent_at,
            )
            await session.flush()
    if success and next_due_at is not None:
        # The next message in this same chat cannot pass the existing GCRA
        # window yet. Avoid claiming it solely to defer it again; retain any
        # later delay already declared by the published chain.
        await session.execute(update(DeliveryOperation).where(
            DeliveryOperation.flow_delivery_id == operation.flow_delivery_id,
            DeliveryOperation.depends_on_operation_id == operation.id,
            DeliveryOperation.status.in_(("scheduled", "retry")),
            DeliveryOperation.due_at < next_due_at,
        ).values(due_at=next_due_at))
    if not success:
        await session.execute(
            update(DeliveryOperation)
            .where(
                DeliveryOperation.flow_delivery_id == operation.flow_delivery_id,
                DeliveryOperation.status.in_(("scheduled", "retry")),
            )
            .values(status="cancelled", error="dependency_failed")
        )
        cancelled_ad_operations = select(DeliveryOperation.id).where(
            DeliveryOperation.flow_delivery_id == operation.flow_delivery_id,
            DeliveryOperation.status == "cancelled",
        )
        cancelled_ids = list(await session.scalars(cancelled_ad_operations))
        for cancelled_id in cancelled_ids:
            await mark_ad_operation(
                session,
                cancelled_id,
                status="cancelled",
                error="dependency_failed",
            )
    counts, client_counts = await _delivery_counts(session, operation.flow_delivery_id)
    pending = sum(counts.get(item, 0) for item in ("scheduled", "retry", "processing"))
    final_status: str | None = None
    target_kind = "unknown"
    if pending == 0:
        if client_counts.get("failed", 0):
            final_status = "partial" if client_counts.get("sent", 0) else "failed"
        else:
            final_status = "completed"
        await session.execute(
            update(FlowDelivery)
            .where(FlowDelivery.id == operation.flow_delivery_id)
            .values(status=final_status, completed_at=datetime.now(UTC))
        )
        delivery = await session.get(FlowDelivery, operation.flow_delivery_id)
        if delivery is not None:
            target_kind = "join_request" if delivery.target_chat_id is not None else "private"
        if delivery is not None and delivery.target_chat_id is not None:
            if final_status == "completed":
                metric_result = "sent"
            elif final_status == "partial":
                metric_result = "partial"
            elif error in CLIENT_FAILURES:
                metric_result = "unreachable"
            else:
                metric_result = "failed"
            JOIN_REQUEST_GREETINGS.labels(metric_result).inc()
    if get_settings().flow_scenarios_enabled and not sum(
        client_counts.get(item, 0) for item in ("scheduled", "retry", "processing")
    ):
        from .scenarios import chain_finished
        finished_delivery = await session.get(FlowDelivery, operation.flow_delivery_id)
        if finished_delivery is not None:
            await chain_finished(session, finished_delivery,
                outcome="partial" if client_counts.get("failed", 0) else "completed")
    await session.commit()
    if not success:
        count_delivery_failure(error)
        log_delivery_failure(operation_id=operation.id, delivery_id=operation.flow_delivery_id,
                             method=operation.operation_type, reason=error, media=operation.media,
                             target_kind=target_kind)
    return final_status


async def _delivery_counts(session: AsyncSession, delivery_id: int) -> tuple[dict[str, int], dict[str, int]]:
    rows = (await session.execute(select(DeliveryOperation.status,
        func.count(DeliveryOperation.id),
        func.count(DeliveryOperation.id).filter(AdImpression.id.is_(None)))
        .outerjoin(AdImpression, ad_operation_condition())
        .where(DeliveryOperation.flow_delivery_id == delivery_id)
        .group_by(DeliveryOperation.status))).all()
    return ({str(status): int(total) for status, total, _ in rows},
            {str(status): int(total) for status, _, total in rows})


async def _lock_active_operations(session: AsyncSession, delivery_id: int) -> list[int]:
    # Claim/finish lock operations before the flow. Cancellation and membership
    # closure must follow that order too, including when called in an outer TX.
    return list(await session.scalars(select(DeliveryOperation.id).where(
        DeliveryOperation.flow_delivery_id == delivery_id,
        DeliveryOperation.status.in_(("scheduled", "retry", "processing")),
    ).order_by(DeliveryOperation.id).with_for_update()))


async def cancel_delivery_operations(
    session: AsyncSession,
    delivery_id: int,
    *,
    reason: str,
    commit: bool = True,
) -> str | None:
    """Cancel every unfinished operation and atomically terminalize its flow."""
    cancelled_ids = await _lock_active_operations(session, delivery_id)
    delivery = await session.scalar(
        select(FlowDelivery).where(FlowDelivery.id == delivery_id).with_for_update()
    )
    if delivery is None:
        return None
    terminal = delivery.status in {"completed", "partial", "failed", "cancelled", "unreachable"}
    await session.execute(
        update(DeliveryOperation)
        .where(
            DeliveryOperation.flow_delivery_id == delivery_id,
            DeliveryOperation.status.in_(("scheduled", "retry", "processing")),
        )
        .values(
            status="cancelled",
            lease_owner=None,
            lease_expires_at=None,
            error=reason[:500],
        )
    )
    for operation_id in cancelled_ids:
        await mark_ad_operation(session, operation_id, status="cancelled", error=reason)
    if terminal:
        # A worker may have held a lease while another operation completed the
        # flow. Clear that orphan without changing the already recorded result.
        if commit:
            await session.commit()
        return delivery.status
    _counts, counts = await _delivery_counts(session, delivery_id)
    if counts.get("cancelled", 0):
        final_status = "partial" if counts.get("sent", 0) else "cancelled"
    elif counts.get("failed", 0):
        final_status = "partial" if counts.get("sent", 0) else "failed"
    else:
        final_status = "completed"
    delivery.status = final_status
    delivery.completed_at = datetime.now(UTC)
    if delivery.target_chat_id is not None:
        JOIN_REQUEST_GREETINGS.labels(
            "sent" if final_status == "completed" else
            "expired" if reason == "join_request_window_expired" else final_status
        ).inc()
    if commit:
        await session.commit()
    return final_status


async def close_temporary_delivery(session: AsyncSession, delivery_id: int) -> bool:
    """Called inside the membership transaction; never invent write access."""
    await _lock_active_operations(session, delivery_id)
    delivery = await session.scalar(select(FlowDelivery).where(FlowDelivery.id == delivery_id).with_for_update())
    if delivery is None or delivery.target_chat_id is None or delivery.status not in {"scheduled", "processing"}:
        return False
    contact = await session.get(Contact, delivery.contact_id)
    if contact is not None and contact.bot_started:
        delivery.target_chat_id = None
        delivery.target_expires_at = None
        return False  # Stable private-chat access remains; no delivery incident.
    await cancel_delivery_operations(session, delivery.id, reason="join_request_already_processed", commit=False)
    return True
