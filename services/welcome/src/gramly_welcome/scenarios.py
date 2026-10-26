"""Durable single-chain execution; existing delivery jobs carry the message work."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import exists, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .db import execution_connection, owner_engine, session_factory
from .models import (
    Channel,
    ChannelMembership,
    Contact,
    ContentFlowVersion,
    EventLog,
    FlowDelivery,
    FlowExecutionState,
    FlowScenario,
    ManagedBot,
)


def actor_key(bot_id: int, telegram_id: int) -> str:
    return f"flow-execution:{bot_id}:{telegram_id}"


@asynccontextmanager
async def execution_lock(bot_id: int, telegram_id: int) -> AsyncIterator[None]:
    if not get_settings().flow_scenarios_enabled:
        yield
        return
    # Direct-primary session locks span Telegram I/O without holding a transaction.
    if not get_settings().owner_database_url:
        raise RuntimeError("Scenarios require the configured direct-primary owner database")
    async with owner_engine().connect() as connection:
        token = None
        try:
            key = actor_key(bot_id, telegram_id)
            await connection.execute(text("SELECT pg_advisory_lock(hashtextextended(:key,0))"), {"key": key})
            await connection.commit()
            token = execution_connection.set(connection)
            yield
        except BaseException:
            # A cancelled lock acquisition may have reached PostgreSQL; discard its session.
            await asyncio.shield(connection.invalidate())
            raise
        finally:
            if token is not None:
                execution_connection.reset(token)
            if not connection.invalidated:
                try:
                    if connection.in_transaction():
                        await connection.rollback()
                    await connection.execute(
                        text("SELECT pg_advisory_unlock(hashtextextended(:key,0))"), {"key": key}
                    )
                    await connection.commit()
                except BaseException:
                    await asyncio.shield(connection.invalidate())
                    raise


async def _state(session: AsyncSession, bot_id: int, contact_id: int) -> FlowExecutionState | None:
    return await session.get(
        FlowExecutionState, (bot_id, contact_id), with_for_update=True, populate_existing=True
    )


def record(
    session: AsyncSession, bot: ManagedBot, state: FlowExecutionState, event: str, reason: str
) -> None:
    session.add(
        EventLog(
            bot_id=bot.id,
            owner_id=bot.owner_id,
            event_type=event,
            message=reason,
            context={
                "generation": state.generation,
                "trigger": state.trigger,
                "channel_id": state.trigger_channel_id,
            },
        )
    )


async def _cancel(session: AsyncSession, bot: ManagedBot, state: FlowExecutionState, reason: str) -> None:
    from .flow_delivery import cancel_delivery_operations

    if state.active_delivery_id is not None:
        await cancel_delivery_operations(session, state.active_delivery_id, reason=reason, commit=False)
        record(session, bot, state, "scenario_cancelled", reason)
    state.active_delivery_id = None
    state.idle_due_at = None


async def _arm_idle(session: AsyncSession, bot: ManagedBot, state: FlowExecutionState, now: datetime) -> None:
    idle = await session.scalar(
        select(FlowScenario).where(
            FlowScenario.bot_id == bot.id, FlowScenario.trigger == "idle", FlowScenario.enabled.is_(True)
        )
    )
    state.idle_due_at = None
    if idle is None or (state.idle_used and not idle.repeat):
        state.phase = "paused"
        return
    subscribed = bool(
        await session.scalar(
            select(
                exists().where(
                    ChannelMembership.contact_id == state.contact_id,
                    ChannelMembership.status == "active",
                    ChannelMembership.channel_id == Channel.id,
                    Channel.bot_id == bot.id,
                    Channel.is_active.is_(True),
                    Channel.connection_enabled.is_(True),
                )
            )
        )
    )
    if subscribed and not idle.continue_after_subscription:
        state.phase = "paused"
        record(session, bot, state, "scenario_idle_paused", "subscribed")
        return
    state.phase = "idle"
    state.idle_due_at = max(now, state.last_activity_at) + timedelta(seconds=idle.idle_seconds)
    record(session, bot, state, "scenario_idle_armed", "full_interval")


async def bind_main_delivery(
    session: AsyncSession, bot: ManagedBot, channel_id: int, contact_id: int, delivery_id: int
) -> None:
    if not get_settings().flow_scenarios_enabled:
        return
    contact = await session.get(Contact, contact_id)
    if contact is None or not contact.bot_started:
        return
    configured = await session.scalar(
        select(FlowScenario.id).where(FlowScenario.bot_id == bot.id, FlowScenario.enabled.is_(True)).limit(1)
    )
    if configured is None and await session.get(FlowExecutionState, (bot.id, contact_id)) is None:
        return
    now = datetime.now(UTC)
    await session.execute(
        insert(FlowExecutionState)
        .values(bot_id=bot.id, contact_id=contact_id, origin_channel_id=channel_id, last_activity_at=now)
        .on_conflict_do_nothing()
    )
    state = await _state(session, bot.id, contact_id)
    assert state is not None
    if state.active_delivery_id == delivery_id:
        return
    await _cancel(session, bot, state, "new_main_chain")
    state.generation += 1
    state.active_delivery_id, state.origin_channel_id = delivery_id, channel_id
    state.phase, state.trigger, state.trigger_channel_id = "running", "main", channel_id
    state.last_activity_at, state.idle_used = now, False
    record(session, bot, state, "scenario_chain_started", "main_chain")


async def _start(
    session: AsyncSession, bot: ManagedBot, state: FlowExecutionState, scenario: FlowScenario
) -> None:
    from .flow_delivery import schedule_content_flow

    version_id = await session.scalar(
        select(ContentFlowVersion.id).where(
            ContentFlowVersion.flow_id == scenario.flow_id, ContentFlowVersion.status == "published"
        )
    )
    if version_id is None:
        state.phase, state.idle_due_at = "paused", None
        scenario.enabled, scenario.availability_error = False, "Нет опубликованной версии"
        return
    await _cancel(session, bot, state, "new_trigger:" + scenario.trigger)
    state.generation += 1
    delivery = await schedule_content_flow(
        session,
        bot=bot,
        channel_id=scenario.channel_id,
        contact_id=state.contact_id,
        event_key=f"scenario:{scenario.id}:{state.contact_id}:{state.execution_epoch}:{state.generation}",
        kind="scenario",
        selected_version_id=version_id,
    )
    state.active_delivery_id = delivery
    state.trigger, state.trigger_channel_id = scenario.trigger, scenario.channel_id
    state.phase = "running" if delivery is not None else "paused"
    state.idle_due_at = None
    if scenario.trigger == "idle":
        state.idle_used = True
    record(session, bot, state, "scenario_chain_started", scenario.trigger)


async def observe_event(session: AsyncSession, bot_id: int, update_id: int, payload: dict[str, Any]) -> None:
    from .processor import _telegram_user

    user = _telegram_user(payload)
    if user is None or user.get("is_bot"):
        return
    contact = await session.scalar(
        select(Contact).where(Contact.bot_id == bot_id, Contact.telegram_id == int(user["id"]))
    )
    if contact is None:
        return
    bot = await session.get(ManagedBot, bot_id)
    if bot is None or not bot.is_active:
        return
    state = await _state(session, bot_id, contact.id)
    if not contact.bot_started or contact.delivery_status == "dead":
        if state is not None:
            await _cancel(session, bot, state, "bot_unavailable_to_user")
            state.phase, state.last_update_id = "stopped", max(update_id, state.last_update_id)
        return
    if state is None:
        configured = await session.scalar(
            select(FlowScenario.id)
            .where(FlowScenario.bot_id == bot_id, FlowScenario.enabled.is_(True))
            .limit(1)
        )
        if configured is None:
            return
        # Enrol only on a new event. Existing contacts are never backfilled.
        state = FlowExecutionState(
            bot_id=bot_id,
            contact_id=contact.id,
            phase="paused",
            generation=0,
            last_update_id=-1,
            last_activity_at=datetime.now(UTC),
        )
        current = await session.scalar(
            select(FlowDelivery)
            .where(
                FlowDelivery.bot_id == bot_id,
                FlowDelivery.contact_id == contact.id,
                FlowDelivery.status.in_(["scheduled", "processing"]),
            )
            .order_by(FlowDelivery.id.desc())
            .limit(1)
        )
        if current is not None:
            state.active_delivery_id, state.origin_channel_id = current.id, current.channel_id
            state.phase, state.trigger = "running", "main"
        session.add(state)
        await session.flush()
    if update_id <= state.last_update_id:
        return
    message, join, member = (payload.get(k) or {} for k in ("message", "chat_join_request", "chat_member"))
    body = str(message.get("text") or "")
    command = body.split(maxsplit=1)[0].split("@", 1)[0].lower() if body else ""
    if contact.consent_status in {"unsubscribed", "blocked"} or command == "/stop":
        await _cancel(session, bot, state, "user_stopped")
        state.phase, state.last_update_id = "stopped", update_id
        return
    if state.phase == "stopped" and command not in {"/subscribe", "/start"}:
        return
    trigger, channel_id = "", None
    if message.get("chat", {}).get("type") == "private":
        trigger = "text" if body and not command.startswith("/") else "activity"
    elif (payload.get("callback_query") or {}).get("message", {}).get("chat", {}).get("type") == "private":
        trigger = "activity"
    elif join or member:
        raw_channel = (join or member).get("chat", {}).get("id")
        channel_id = await session.scalar(
            select(Channel.id).where(
                Channel.bot_id == bot_id,
                Channel.telegram_id == raw_channel,
                Channel.is_active.is_(True),
                Channel.connection_enabled.is_(True),
            )
        )
        if channel_id is None:
            return
        if join:
            trigger = "join_request"
        else:

            def active(value: dict[str, Any]) -> bool:
                return value.get("status") in {"member", "administrator", "creator"} or (
                    value.get("status") == "restricted" and bool(value.get("is_member"))
                )

            before, after = (
                active(member.get("old_chat_member") or {}),
                active(member.get("new_chat_member") or {}),
            )
            trigger = "joined" if after and not before else "left" if before and not after else ""
    if not trigger:
        return
    state.last_update_id, state.last_activity_at, state.idle_used = update_id, datetime.now(UTC), False
    record(session, bot, state, "scenario_activity", trigger)
    if state.phase == "running" and (
        state.trigger == "idle"
        or (trigger == "left" and state.trigger == "joined" and state.trigger_channel_id == channel_id)
    ):
        await _cancel(session, bot, state, "activity:" + trigger)
        state.phase = "idle"
    target = await session.scalar(
        select(FlowScenario).where(
            FlowScenario.bot_id == bot_id,
            FlowScenario.enabled.is_(True),
            FlowScenario.trigger == trigger,
            FlowScenario.channel_id == channel_id
            if trigger in {"joined", "join_request"}
            else FlowScenario.channel_id.is_(None),
        )
    )
    if target is not None:
        await _start(session, bot, state, target)
    elif state.phase != "running":
        await _arm_idle(session, bot, state, state.last_activity_at)


async def chain_finished(session: AsyncSession, delivery: FlowDelivery, *, outcome: str) -> None:
    if not get_settings().flow_scenarios_enabled:
        return
    state = await _state(session, delivery.bot_id, delivery.contact_id)
    if state is None or state.active_delivery_id != delivery.id:
        return
    if state.phase != "running":
        if delivery.status in {"completed", "partial", "failed", "cancelled", "unreachable"}:
            state.active_delivery_id = None
        return
    bot = await session.get(ManagedBot, delivery.bot_id)
    if bot is None:
        return
    record(session, bot, state, "scenario_chain_finished", outcome)
    if outcome in {"completed", "partial"}:
        await _arm_idle(session, bot, state, datetime.now(UTC))
    else:
        state.phase, state.idle_due_at = "paused", None
    if delivery.status in {"completed", "partial", "failed", "cancelled", "unreachable"}:
        state.active_delivery_id = None


async def run_due_timers(*, limit: int = 100) -> int:
    if not get_settings().flow_scenarios_enabled:
        return 0
    now = datetime.now(UTC)
    async with session_factory() as session:
        candidates = (
            await session.execute(
                select(FlowExecutionState.bot_id, FlowExecutionState.contact_id, Contact.telegram_id)
                .join(Contact, Contact.id == FlowExecutionState.contact_id)
                .where(FlowExecutionState.idle_due_at <= now)
                .order_by(FlowExecutionState.idle_due_at)
                .limit(limit)
            )
        ).all()
    ran = 0
    for bot_id, contact_id, telegram_id in candidates:
        async with execution_lock(bot_id, telegram_id), session_factory() as session, session.begin():
            state = await _state(session, bot_id, contact_id)
            if state is None or state.idle_due_at is None or state.idle_due_at > now:
                continue
            bot, contact = await session.get(ManagedBot, bot_id), await session.get(Contact, contact_id)
            if (
                bot is None
                or not bot.is_active
                or contact is None
                or not contact.bot_started
                or contact.delivery_status == "dead"
                or contact.consent_status in {"unsubscribed", "blocked"}
            ):
                state.phase, state.idle_due_at = "stopped", None
                continue
            config = await session.scalar(
                select(FlowScenario).where(
                    FlowScenario.bot_id == bot_id,
                    FlowScenario.trigger == "idle",
                    FlowScenario.enabled.is_(True),
                )
            )
            if config is None:
                state.idle_due_at = None
                continue
            # Membership can change while a timer waits; never send from stale eligibility.
            previous_due = state.idle_due_at
            await _arm_idle(session, bot, state, now)
            if state.phase != "idle":
                continue
            state.idle_due_at = previous_due
            await _start(session, bot, state, config)
            ran += 1
    return ran


async def observe_bot_rights(session: AsyncSession, bot_id: int, payload: dict[str, Any]) -> None:
    event = payload.get("my_chat_member")
    if not isinstance(event, dict):
        return
    new = event.get("new_chat_member") or {}
    scenarios = await session.scalars(
        select(FlowScenario)
        .join(Channel)
        .where(
            FlowScenario.bot_id == bot_id,
            Channel.telegram_id == (event.get("chat") or {}).get("id"),
            FlowScenario.enabled.is_(True),
        )
    )
    for item in scenarios:
        issue = ""
        if new.get("status") not in {"administrator", "creator"}:
            issue = "Бот потерял права администратора канала"
        elif (
            item.trigger == "join_request"
            and new.get("status") != "creator"
            and not new.get("can_invite_users")
        ):
            issue = "Бот потерял право приглашать пользователей"
        if issue:
            item.enabled, item.availability_error = False, issue
            item.revision += 1
            bot = await session.get(ManagedBot, bot_id)
            if bot is not None:
                session.add(
                    EventLog(
                        bot_id=bot_id,
                        owner_id=bot.owner_id,
                        event_type="scenario_rights_lost",
                        message=issue,
                        context={"scenario_id": item.id, "channel_id": item.channel_id},
                    )
                )
