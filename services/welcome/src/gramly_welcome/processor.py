from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .audience import (
    CONSENT_VERSION,
    answer_challenge,
    captcha_required,
    ensure_audience_challenge,
    verify_subscribe_token,
)
from .bot_diagnostics import record_incident
from .channel_approval import approval_not_before, approval_settings, channel_approval_enabled
from .config import get_settings
from .flow_delivery import close_temporary_delivery, schedule_content_flow
from .join_activation import (
    ActivationContext,
    activation_token_valid,
    create_or_refresh_activation,
    grant_activation,
    load_activation_context,
)
from .join_request_policy import (
    JOIN_REQUEST_MAX_TIMELINE_SECONDS,
    OPEN_JOIN_REQUEST_SQL_PREDICATE,
    message_window,
    temporary_chat_available,
)
from .metrics import JOIN_REQUEST_ACTIVATIONS
from .models import (
    Channel,
    ChannelMembership,
    ClientMessage,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    DepartureEvent,
    EventLog,
    FeatureFlag,
    InboxEvent,
    JoinRequest,
    JoinRequestActivation,
    ManagedBot,
)
from .repository import close_open_join_request
from .retention_stats import register_contacts
from .rotation import (
    record_rotation_conversion,
    schedule_rotation_recommendation,
    sync_rotation_channel,
)

ACTIONABLE_UPDATE_KEYS = (
    "my_chat_member",
    "message",
    "chat_join_request",
    "chat_member",
    "pre_checkout_query",
    "callback_query",
)


async def _join_request_greetings_enabled(session: AsyncSession, bot_id: int) -> bool:
    flag = await session.get(FeatureFlag, "join_request_greetings")
    if flag is None or not flag.enabled:
        return False
    configured = flag.config.get("bot_ids", []) if isinstance(flag.config, dict) else []
    if not isinstance(configured, list) or not configured:
        return True
    return bot_id in {int(value) for value in configured if str(value).isdigit()}


def membership_transition_flags(
    stored_status: str | None, *, old_active: bool, new_active: bool
) -> tuple[bool, bool]:
    was_active = stored_status == "active" if stored_status is not None else old_active
    return not was_active and new_active, was_active and not new_active


def _join_request_upsert(
    *,
    bot: ManagedBot,
    channel_id: int,
    contact_id: int,
    update_id: int,
    user_chat_id: int | None,
    message_window_expires_at: datetime,
    due_at: datetime | None,
    now: datetime,
    channel_policy: tuple[bool, int] | None = None,
    not_before_at: datetime | None = None,
) -> Any:
    """Insert a request or refresh an older still-open application.

    Telegram issues a new short-lived ``user_chat_id`` when somebody applies
    again. Keeping the old open row would discard that new messaging window,
    so the partial unique conflict is deliberately treated as a refresh. Inbox
    idempotency still prevents the same Telegram update from being processed
    twice.
    """

    auto_approve, delay = (
        channel_policy if channel_policy is not None else (bot.auto_approve, bot.approval_delay_seconds)
    )
    status = "scheduled" if auto_approve else "pending"
    statement = insert(JoinRequest).values(
        bot_id=bot.id,
        channel_id=channel_id,
        contact_id=contact_id,
        telegram_update_id=update_id,
        user_chat_id=user_chat_id,
        message_window_expires_at=message_window_expires_at,
        welcome_delivery_id=None,
        status=status,
        delay_snapshot_seconds=delay,
        approval_not_before_at=not_before_at,
        due_at=due_at,
        attempts=0,
        lease_owner=None,
        lease_expires_at=None,
        error="",
        created_at=now,
        processed_at=None,
    )
    return statement.on_conflict_do_update(
        index_elements=[JoinRequest.channel_id, JoinRequest.contact_id],
        index_where=text(OPEN_JOIN_REQUEST_SQL_PREDICATE),
        set_={
            "telegram_update_id": statement.excluded.telegram_update_id,
            "user_chat_id": statement.excluded.user_chat_id,
            "message_window_expires_at": statement.excluded.message_window_expires_at,
            "welcome_delivery_id": None,
            "status": statement.excluded.status,
            "delay_snapshot_seconds": statement.excluded.delay_snapshot_seconds,
            "approval_not_before_at": statement.excluded.approval_not_before_at,
            "due_at": statement.excluded.due_at,
            "attempts": 0,
            "lease_owner": None,
            "lease_expires_at": None,
            "error": "",
            "created_at": statement.excluded.created_at,
            "processed_at": None,
        },
    ).returning(JoinRequest.id)


def is_actionable_payload(payload: dict[str, Any]) -> bool:
    return any(isinstance(payload.get(key), dict) for key in ACTIONABLE_UPDATE_KEYS)


def _telegram_user(payload: dict[str, Any]) -> dict[str, Any] | None:
    membership = payload.get("my_chat_member") or {}
    private_chat = membership.get("chat") or {}
    if private_chat.get("type") == "private" and "id" in private_chat:
        return {"id": private_chat["id"]}
    for event_name in ("chat_join_request", "chat_member"):
        event = payload.get(event_name)
        if not isinstance(event, dict):
            continue
        if event_name == "chat_join_request":
            user = event.get("from")
        else:
            member = event.get("new_chat_member")
            user = member.get("user") if isinstance(member, dict) else None
        if isinstance(user, dict):
            return user
    message = payload.get("message")
    user = message.get("from") if isinstance(message, dict) else None
    if not isinstance(user, dict):
        callback = payload.get("callback_query")
        user = callback.get("from") if isinstance(callback, dict) else None
    return user if isinstance(user, dict) else None


async def _upsert_contact(
    session: AsyncSession, bot_id: int, user: dict[str, Any], bot_started: bool = False,
    source_channel_id: int | None = None,
) -> int:
    statement = (
        insert(Contact)
        .values(
            bot_id=bot_id,
            telegram_id=int(user["id"]),
            username=str(user.get("username") or ""),
            first_name=str(user.get("first_name") or ""),
            last_name=str(user.get("last_name") or ""),
            language_code=str(user.get("language_code") or "unknown"),
            bot_started=bot_started,
            delivery_status="live" if bot_started else "unknown",
            personal_dialog_started_at=datetime.now(UTC) if bot_started else None,
            source_channel_id=source_channel_id,
            first_seen_at=datetime.now(UTC),
        )
        .on_conflict_do_update(
            constraint="uq_contact_bot_telegram",
            set_={
                "username": str(user.get("username") or ""),
                "first_name": str(user.get("first_name") or ""),
                "last_name": str(user.get("last_name") or ""),
                "language_code": str(user.get("language_code") or "unknown"),
                "bot_started": True if bot_started else Contact.bot_started,
                "personal_dialog_started_at": (
                    func.coalesce(Contact.personal_dialog_started_at, datetime.now(UTC))
                    if bot_started else Contact.personal_dialog_started_at
                ),
                "delivery_status": "live" if bot_started else Contact.delivery_status,
                "last_error": "" if bot_started else Contact.last_error,
                "consent_status": (
                    case((Contact.consent_status == "blocked", "none"), else_=Contact.consent_status)
                    if bot_started else Contact.consent_status
                ),
                "source_channel_id": func.coalesce(Contact.source_channel_id, source_channel_id),
                "last_seen_at": datetime.now(UTC),
            },
        )
        .returning(Contact.id)
    )
    contact_id = int(await session.scalar(statement))
    registry_key = get_settings().contact_registry_hmac_key
    if registry_key:
        identity = (await session.execute(select(ManagedBot.telegram_id, Contact.first_seen_at)
            .join(Contact, Contact.bot_id == ManagedBot.id)
            .where(Contact.id == contact_id, ManagedBot.id == bot_id))).one()
        await register_contacts(session, [(identity[0], int(user["id"]), identity[1])], registry_key)
    return contact_id


async def _upsert_channel(session: AsyncSession, bot_id: int, chat: dict[str, Any]) -> int | None:
    # Membership notifications are metadata, never permission to connect a chat.
    channel = await session.scalar(select(Channel).where(
        Channel.bot_id == bot_id, Channel.telegram_id == int(chat["id"]),
        Channel.connection_enabled.is_(True), Channel.is_active.is_(True),
    ).with_for_update(key_share=True))
    if channel is None:
        return None
    channel.title = str(chat.get("title") or chat["id"])
    channel.username = str(chat.get("username") or "")
    return channel.id


async def _private_activation_contexts(
    session: AsyncSession, bot: ManagedBot, telegram_id: int, token: str | None,
) -> tuple[list[ActivationContext], ActivationContext | None]:
    # Snapshot this actor's intents before Contact writes; later joins see the new private-start evidence.
    actor = select(Contact.id).where(Contact.bot_id == bot.id, Contact.telegram_id == telegram_id)
    pending = list((await session.execute(
        select(JoinRequestActivation, JoinRequest.channel_id, JoinRequest.welcome_delivery_id)
        .join(JoinRequest, JoinRequest.id == JoinRequestActivation.join_request_id)
        .where(JoinRequestActivation.bot_id == bot.id, JoinRequestActivation.contact_id.in_(actor),
               JoinRequestActivation.expires_at > datetime.now(UTC))
        .distinct(JoinRequest.channel_id).order_by(JoinRequest.channel_id, JoinRequestActivation.id.desc())
    )).all())
    wanted = {activation.public_id: channel_id for activation, channel_id, welcome_id in pending
              if activation.delivery_id is None and welcome_id is None}
    pending_ids = set(wanted)
    token_id = None
    if token is not None:
        try:
            public_id = uuid.UUID(hex=token.split("_", 1)[0])
        except ValueError:
            pass
        else:
            row = (await session.execute(
                select(JoinRequestActivation, JoinRequest.channel_id)
                .join(JoinRequest, JoinRequest.id == JoinRequestActivation.join_request_id)
                .where(JoinRequestActivation.public_id == public_id, JoinRequestActivation.bot_id == bot.id,
                       JoinRequestActivation.contact_id.in_(actor))
            )).one_or_none()
            if row is not None and activation_token_valid(row[0], bot, token):
                token_id = public_id
                wanted[public_id] = row[1]
    if not wanted:
        return [], None
    # Lock every channel first: loading one context at a time would hold Contact while waiting on the next channel.
    # NO KEY UPDATE fences channel writers while permitting Contact/challenge FK KEY SHARE.
    await session.execute(select(Channel.id).where(Channel.bot_id == bot.id, Channel.id.in_(wanted.values()))
                          .order_by(Channel.id).with_for_update(key_share=True))
    contexts = {}
    for public_id in sorted(wanted, key=lambda key: (wanted[key], str(key))):
        context = await load_activation_context(session, public_id=public_id, for_update=True,
                                                bot_id=bot.id, telegram_id=telegram_id)
        if context is not None:
            contexts[public_id] = context
    return [context for public_id, context in contexts.items() if public_id in pending_ids], contexts.get(token_id) if token_id else None


async def _schedule_greeting(
    session: AsyncSession, bot: ManagedBot, channel_id: int, contact_id: int, event_key: str
) -> None:
    # Serialise the short coalescing check for this contact. A join approval and
    # Telegram's following chat_member update may arrive on different API pods.
    await session.execute(select(Contact.id).where(Contact.id == contact_id).with_for_update())
    await schedule_content_flow(
        session, bot=bot, channel_id=channel_id, contact_id=contact_id, event_key=event_key,
    )


async def _process_bot_membership(session: AsyncSession, bot: ManagedBot, event: dict[str, Any]) -> bool:
    chat = event.get("chat")
    member = event.get("new_chat_member")
    if not isinstance(chat, dict) or not isinstance(member, dict):
        return False
    status = str(member.get("status") or "")
    chat_type = str(chat.get("type") or "")
    if chat_type == "private" and "id" in chat:
        active = status in {"member", "administrator"}
        await session.execute(
            update(Contact)
            .where(Contact.bot_id == bot.id, Contact.telegram_id == int(chat["id"]))
            .values(
                delivery_status="live" if active else "dead",
                bot_started=Contact.bot_started if active else False,
                last_delivery_at=datetime.now(UTC),
                last_error="" if active else "user_blocked_bot",
            )
        )
        return True
    if chat_type not in {"channel", "supergroup"} or "id" not in chat:
        return False
    channel = await session.scalar(select(Channel).where(
        Channel.bot_id == bot.id, Channel.telegram_id == int(chat["id"]),
    ).with_for_update())
    if channel is None:
        return True
    channel_id = channel.id
    active = channel.connection_enabled and status in {"administrator", "creator"}
    await session.execute(
        update(Channel)
        .where(Channel.id == channel_id)
        .values(
            is_active=active,
            can_invite_users=bool(member.get("can_invite_users", False)),
        )
    )
    await sync_rotation_channel(session, bot=bot, channel_id=channel_id, active=active)
    await session.execute(
        insert(EventLog).values(
            bot_id=bot.id,
            owner_id=bot.owner_id,
            event_type="channel_connected" if active else "channel_disconnected",
            level="info",
            message="Telegram channel membership changed",
            context={"chat_id": int(chat["id"]), "active": active},
        )
    )
    return True


async def _membership_transition(
    session: AsyncSession,
    *,
    channel_id: int,
    contact_id: int,
    update_id: int,
    old_active: bool,
    new_active: bool,
) -> tuple[bool, bool]:
    membership = await session.scalar(
        select(ChannelMembership)
        .where(
            ChannelMembership.channel_id == channel_id,
            ChannelMembership.contact_id == contact_id,
        )
        .with_for_update()
    )
    if membership is not None and update_id <= membership.last_update_id:
        return False, False
    joined, left = membership_transition_flags(
        membership.status if membership is not None else None,
        old_active=old_active,
        new_active=new_active,
    )
    now = datetime.now(UTC)
    if membership is None:
        membership = ChannelMembership(
            channel_id=channel_id,
            contact_id=contact_id,
            status="active" if new_active else "left",
            last_update_id=update_id,
            joined_at=now if new_active else None,
            left_at=now if not new_active else None,
            updated_at=now,
        )
        session.add(membership)
    else:
        membership.status = "active" if new_active else "left"
        membership.last_update_id = update_id
        membership.updated_at = now
        if new_active:
            membership.joined_at = now
        else:
            membership.left_at = now
    return joined, left


async def _schedule_departure(
    session: AsyncSession,
    *,
    event: InboxEvent,
    bot: ManagedBot,
    channel_id: int,
    contact_id: int,
    reason: str,
) -> None:
    departure_id = await session.scalar(
        insert(DepartureEvent)
        .values(
            bot_id=bot.id,
            owner_id=bot.owner_id,
            channel_id=channel_id,
            contact_id=contact_id,
            telegram_update_id=event.update_id,
            reason=reason,
        )
        .on_conflict_do_nothing(constraint="uq_departure_bot_update")
        .returning(DepartureEvent.id)
    )
    if departure_id is None:
        return
    delivery_id = await schedule_content_flow(
        session,
        bot=bot,
        channel_id=channel_id,
        contact_id=contact_id,
        event_key=f"farewell:{event.update_id}",
        kind="farewell",
    )
    if delivery_id is not None:
        await session.execute(
            update(DepartureEvent)
            .where(DepartureEvent.id == departure_id)
            .values(farewell_delivery_id=delivery_id)
        )
    await schedule_rotation_recommendation(session, departure_id=int(departure_id))


async def process_event(session: AsyncSession, event: InboxEvent) -> None:
    # Owner updates are handled by the isolated Welcome owner consumer.
    if event.bot_id is None:
        raise RuntimeError("interface consumer is not enabled before cutover")

    # Telegram can deliver many update types that Welcome does not consume
    # (polls, reactions, edited posts, and others). Completing those events is
    # enough: loading the bot and writing one EventLog row per ignored update
    # turns harmless traffic into avoidable database pressure. Keep the raw
    # inbox payload for retention/debugging and only enter the business path
    # for update shapes that can change Welcome state.
    payload = event.payload
    if not is_actionable_payload(payload):
        return

    bot = await session.get(ManagedBot, event.bot_id)
    if bot is None or not bot.is_active:
        return
    membership = payload.get("chat_member")
    approver = membership.get("from") if isinstance(membership, dict) else None
    diagnostics_write = (isinstance(approver, dict) and approver.get("is_bot")
                         and isinstance(approver.get("id"), int) and approver["id"] != bot.telegram_id)
    # Fence config/ownership before channel/contact writes. Only an actual bot-diagnostic writer needs exclusivity.
    await session.refresh(bot, with_for_update={"key_share": True} if diagnostics_write else {"read": True})
    if not bot.is_active:
        return
    bot_membership = payload.get("my_chat_member")
    if isinstance(bot_membership, dict) and await _process_bot_membership(session, bot, bot_membership):
        return
    user = _telegram_user(payload)
    if user is None or "id" not in user:
        return

    callback = payload.get("callback_query")
    if isinstance(callback, dict):
        data = str(callback.get("data") or "")
        if data.startswith("join:"):
            token = data[len("join:"):]
            try:
                activation_public_id = uuid.UUID(hex=token.split("_", 1)[0])
            except ValueError:
                return
            context = await load_activation_context(session, public_id=activation_public_id, for_update=True,
                                                    bot_id=bot.id, telegram_id=int(user["id"]))
            if (context is not None and activation_token_valid(context.activation, context.bot, token)):
                await _upsert_contact(session, bot.id, user)
                await grant_activation(session, context=context,
                    event_key=f"join-request-confirmed:{context.request.telegram_update_id}", persistent_write=False)
            return
        contact_id = await _upsert_contact(session, bot.id, user)
        if data.startswith("consent:"):
            try:
                _, public_token, answer = data.split(":", 2)
            except ValueError:
                return
            result = await answer_challenge(
                session,
                bot_id=bot.id,
                contact_id=contact_id,
                public_token=public_token,
                answer=answer,
            )
            if result in {"wrong", "expired"}:
                session.add(
                    ClientMessage(
                        bot_id=bot.id,
                        contact_id=contact_id,
                        payload={"kind": f"challenge_{result}"},
                    )
                )
        return

    message = payload.get("message")
    if isinstance(message, dict) and isinstance(message.get("chat"), dict):
        chat = message["chat"]
        if chat.get("type") == "private":
            text = str(message.get("text") or "").strip()
            parts = text.split(maxsplit=1)
            start_payload = parts[1] if len(parts) == 2 and parts[0].split("@", 1)[0] == "/start" else ""
            pending, token_context = await _private_activation_contexts(
                session, bot, int(user["id"]), start_payload[len("gramly_"):] if start_payload.startswith("gramly_") else None,
            ) if not start_payload.startswith("sub_") else ([], None)
            contact_id = await _upsert_contact(session, bot.id, user, bot_started=True)
            loaded_contact = pending[0].contact if pending else token_context.contact if token_context is not None else None
            if loaded_contact is not None:
                await session.refresh(loaded_contact)
            if len(parts) == 2 and parts[0].split("@", 1)[0] == "/start" and parts[1].startswith("sub_"):
                subscribe_context = verify_subscribe_token(parts[1], bot.path_secret)
                if subscribe_context is None:
                    return
                step_id, channel_id = subscribe_context
                owned_step = await session.scalar(
                    select(ContentStep.id)
                    .join(ContentFlowVersion, ContentFlowVersion.id == ContentStep.version_id)
                    .join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
                    .join(Channel, Channel.id == channel_id)
                    .where(
                        ContentStep.id == step_id,
                        ContentFlow.bot_id == bot.id,
                        Channel.bot_id == bot.id,
                        Channel.is_active.is_(True),
                    )
                )
                if owned_step is not None:
                    await session.execute(update(Contact).where(
                        Contact.id == contact_id, Contact.bot_id == bot.id,
                    ).values(source_channel_id=channel_id, consent_status="active",
                             consented_at=datetime.now(UTC), consent_version=CONSENT_VERSION,
                             consent_source=f"step:{step_id}", unsubscribed_at=None))
                return
            await ensure_audience_challenge(session, bot=bot, contact_id=contact_id)
            for pending_context in pending:
                if (pending_context.activation.delivery_id is None
                        and pending_context.request.welcome_delivery_id is None):
                    await grant_activation(session, context=pending_context,
                        event_key=f"join-request-activated:{pending_context.request.telegram_update_id}")
            if token_context is not None:
                was_granted = token_context.activation.granted_at is not None
                await grant_activation(session, context=token_context,
                    event_key=f"join-request-activated:{token_context.request.telegram_update_id}")
                if not was_granted:
                    JOIN_REQUEST_ACTIVATIONS.labels("fallback_start").inc()
            return

    join = payload.get("chat_join_request")
    if isinstance(join, dict) and isinstance(join.get("chat"), dict):
        connected_id = await _upsert_channel(session, bot.id, join["chat"])
        if connected_id is None:
            return
        channel_id = connected_id
        contact_id = await _upsert_contact(session, bot.id, user, source_channel_id=channel_id)
        now = datetime.now(UTC)
        message_window_expires_at, approval_deadline = message_window(
            join.get("date"),
            now=now,
        )
        greetings_enabled = await _join_request_greetings_enabled(session, bot.id)
        contact = await session.get(Contact, contact_id)
        assert contact is not None
        eligible_contact = (contact.delivery_status != "dead" and contact.unsubscribed_at is None
                            and contact.consent_status not in {"unsubscribed", "blocked"})
        needs_activation = bool(bot.audience_captcha_enabled and captcha_required(bot, contact)
                                and eligible_contact)
        channel = await session.get(Channel, channel_id)
        assert channel is not None
        per_channel = await channel_approval_enabled(session)
        auto_approve, delay = approval_settings(bot, channel, enabled=per_channel)
        not_before = approval_not_before(
            expires_at=message_window_expires_at,
            created_at=now,
            delay=delay,
        )
        due_at = (
            approval_deadline
            if needs_activation and bot.auto_approve
            else min(now + timedelta(seconds=bot.approval_delay_seconds), approval_deadline)
            if bot.auto_approve
            else None
        )
        if per_channel:
            due_at = (
                max(now, not_before, approval_deadline)
                if auto_approve and needs_activation
                else (max(now, not_before) if auto_approve else None)
            )
        request_id = await session.scalar(
            _join_request_upsert(
                bot=bot,
                channel_id=channel_id,
                contact_id=contact_id,
                update_id=event.update_id,
                user_chat_id=(int(join["user_chat_id"]) if join.get("user_chat_id") is not None else None),
                message_window_expires_at=message_window_expires_at,
                due_at=due_at,
                now=now,
                channel_policy=(auto_approve, delay),
                not_before_at=not_before if per_channel else due_at,
            )
        )
        activation = None
        if needs_activation and join.get("user_chat_id") is not None:
            activation = await create_or_refresh_activation(
                session,
                request_id=int(request_id),
                bot=bot,
                contact_id=contact_id,
                now=now,
            )
        # Captcha qualifies the audience; it must not gate greeting admission.
        if eligible_contact and contact.bot_started and contact.personal_dialog_started_at is not None:
            delivery_id = await schedule_content_flow(
                session,
                bot=bot,
                channel_id=channel_id,
                contact_id=contact_id,
                event_key=f"join-request-known:{event.update_id}",
            )
            if activation is not None:
                activation.delivery_id = delivery_id
        elif (
            eligible_contact and join.get("user_chat_id") is not None
            and (greetings_enabled or bot.audience_captcha_enabled)
            and temporary_chat_available(message_window_expires_at, now=now)
        ):
            delivery_id = await schedule_content_flow(
                session,
                bot=bot,
                channel_id=channel_id,
                contact_id=contact_id,
                event_key=f"join-request:{event.update_id}",
                target_chat_id=int(join["user_chat_id"]),
                target_expires_at=approval_deadline,
                max_timeline_seconds=JOIN_REQUEST_MAX_TIMELINE_SECONDS,
            )
            if activation is not None:
                activation.delivery_id = delivery_id
            if delivery_id is not None:
                await session.execute(
                    update(JoinRequest)
                    .where(JoinRequest.id == request_id)
                    .values(welcome_delivery_id=delivery_id)
                )
            else:
                session.add(
                    EventLog(
                        bot_id=bot.id,
                        owner_id=bot.owner_id,
                        event_type="join_request_greeting_skipped",
                        level="warning",
                        message="No compatible published welcome flow was scheduled",
                        context={"join_request_id": int(request_id)},
                    )
                )
        elif (
            eligible_contact and (greetings_enabled or bot.audience_captcha_enabled)
            and not temporary_chat_available(message_window_expires_at, now=now)
        ):
            session.add(
                EventLog(
                    bot_id=bot.id,
                    owner_id=bot.owner_id,
                    event_type="join_request_greeting_skipped",
                    level="warning",
                    message="Temporary Telegram chat window already expired",
                    context={
                        "join_request_id": int(request_id),
                        "reason": "temporary_chat_expired",
                    },
                )
            )
        return

    member = payload.get("chat_member")
    if isinstance(member, dict) and isinstance(member.get("chat"), dict):
        old = member.get("old_chat_member") or {}
        new = member.get("new_chat_member") or {}
        old_status = str(old.get("status") or "")
        new_status = str(new.get("status") or "")
        active = {"member", "administrator", "creator", "restricted"}
        connected_id = await _upsert_channel(session, bot.id, member["chat"])
        if connected_id is None:
            return
        channel_id = connected_id
        contact_id = await _upsert_contact(session, bot.id, user)
        joined, left = await _membership_transition(
            session,
            channel_id=channel_id,
            contact_id=contact_id,
            update_id=event.update_id,
            old_active=old_status in active and (old_status != "restricted" or bool(old.get("is_member"))),
            new_active=new_status in active and (new_status != "restricted" or bool(new.get("is_member"))),
        )
        if joined:
            open_request = await close_open_join_request(
                session,
                channel_id=channel_id,
                contact_id=contact_id,
            )
            had_request_delivery = open_request is not None and open_request.welcome_delivery_id is not None
            if had_request_delivery:
                assert open_request is not None and open_request.welcome_delivery_id is not None
                interrupted = await close_temporary_delivery(session, open_request.welcome_delivery_id)
                approver = member.get("from") or {}
                if (
                    interrupted
                    and approver.get("is_bot")
                    and isinstance(approver.get("id"), int)
                    and approver["id"] != bot.telegram_id
                ):
                    await record_incident(
                        session,
                        bot.id,
                        "external_approval",
                        channel_id=channel_id,
                        approver_id=int(approver["id"]),
                        approver_username=str(approver.get("username") or ""),
                        delivery_id=open_request.welcome_delivery_id,
                    )
            activation = (
                await session.scalar(
                    select(JoinRequestActivation).where(
                        JoinRequestActivation.join_request_id == open_request.id
                    )
                )
                if open_request is not None
                else None
            )
            raw_invite = member.get("invite_link")
            invite_link = str(raw_invite.get("invite_link") or "") if isinstance(raw_invite, dict) else ""
            if invite_link:
                await record_rotation_conversion(
                    session,
                    destination_channel_id=channel_id,
                    telegram_user_id=int(user["id"]),
                    telegram_update_id=event.update_id,
                    invite_link=invite_link,
                )
            if activation is not None:
                if activation.granted_at is None:
                    activation.status = "approved_without_activation"
            if not had_request_delivery:
                await _schedule_greeting(
                    session, bot, channel_id, contact_id, f"chat-member:{event.update_id}"
                )
        elif left:
            await _schedule_departure(
                session,
                event=event,
                bot=bot,
                channel_id=channel_id,
                contact_id=contact_id,
                reason="kicked" if new_status == "kicked" else "left",
            )
        return
