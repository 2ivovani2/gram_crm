"""One inactivity notice per buyer activity generation; the worker gates Hello pressure."""
import json
from datetime import datetime, timedelta

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    UniqueConstraint,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from .config import Settings
from .content import current_assignment_conditions
from .content_models import BundleAssignment
from .crypto import TokenKeyring
from .models import Base, CatalogItem, InboxEvent, ManagedBot, Outbox, ProgramAssignment, utcnow


class BuyerNotificationState(Base):
    __tablename__ = "partners_buyer_notification_state"
    __table_args__ = (
        UniqueConstraint("instance_id", "telegram_user_id", "is_test"),
        CheckConstraint("generation >= 1 AND telegram_user_id > 0", name="partners_buyer_notification_state_check"),
        Index("partners_buyer_notification_due", "due_at", "id", postgresql_where=text("due_at IS NOT NULL")),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    bot_id: Mapped[int] = mapped_column(ForeignKey("partners_managed_bot.id", ondelete="RESTRICT"))
    instance_id: Mapped[int] = mapped_column(ForeignKey("partners_program_assignment.id", ondelete="RESTRICT"))
    telegram_user_id: Mapped[int] = mapped_column(BigInteger)
    is_test: Mapped[bool] = mapped_column(Boolean)
    opted_out: Mapped[bool] = mapped_column(Boolean, default=False)
    generation: Mapped[int] = mapped_column(Integer, default=1)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


async def record_activity(session: AsyncSession, settings: Settings, bot: ManagedBot,
                          instance: ProgramAssignment, event: InboxEvent, update: dict) -> str | None:
    """Caller commits with its Inbox receipt; return an explicit on/off control for acknowledgement."""
    callback = update.get("callback_query")
    node = callback if isinstance(callback, dict) else update.get("message")
    if not isinstance(node, dict):
        return None
    message = node.get("message") if callback else node
    if not isinstance(message, dict):
        return None
    chat, sender = message.get("chat"), node.get("from")
    if not isinstance(chat, dict) or not isinstance(sender, dict):
        return None
    actor = sender.get("id")
    if (type(actor) is not int or not 0 < actor <= 2**63 - 1 or chat.get("type") != "private"
            or type(chat.get("id")) is not int or chat["id"] != actor
            or event.bot_id != bot.id or event.actor_telegram_id != actor
            or not event.source_key.startswith("client:") or event.created_at is None):
        return None
    current = await session.scalar(select(ProgramAssignment.id).join(
        ManagedBot, ManagedBot.id == ProgramAssignment.bot_id).where(
            ProgramAssignment.id == instance.id, ProgramAssignment.bot_id == bot.id,
            ProgramAssignment.ended_at.is_(None), ManagedBot.status == "active",
            ManagedBot.program_id == ProgramAssignment.program_id))
    if current is None:
        return None
    at = event.created_at
    is_test = settings.payment_environment == "test"
    created = await session.scalar(insert(BuyerNotificationState).values(
        bot_id=bot.id, instance_id=instance.id, telegram_user_id=actor, is_test=is_test,
        generation=1, opted_out=False, last_activity_at=at,
    ).on_conflict_do_nothing(index_elements=["instance_id", "telegram_user_id", "is_test"])
        .returning(BuyerNotificationState.id))
    state = await session.scalar(select(BuyerNotificationState).where(
        BuyerNotificationState.instance_id == instance.id, BuyerNotificationState.telegram_user_id == actor,
        BuyerNotificationState.is_test.is_(is_test)).with_for_update().execution_options(populate_existing=True))
    if not created and at <= state.last_activity_at:
        return None
    if not created:
        state.generation += 1
    state.last_activity_at = at
    words = str(message.get("text", "")).split(maxsplit=1) if not callback else []
    command = words[0].split("@", 1)[0] if words else ""
    argument = words[1].strip().lower() if len(words) == 2 else ""
    data = node.get("data") if callback else None
    control = "off" if (command == "/stop" or data == "notice:off"
                        or (command == "/notifications" and argument == "off")) else (
        "on" if data == "notice:on" or (command == "/notifications" and argument in {"", "on"}) else None)
    if control is not None:
        state.opted_out = control == "off"
    state.due_at = None if state.opted_out else at + timedelta(seconds=180)
    return control


async def _eligible_state(session: AsyncSession, settings: Settings, state: BuyerNotificationState) -> bool:
    if state.opted_out or state.is_test != (settings.payment_environment == "test"):
        return False
    available = await session.scalar(select(BundleAssignment.id).join(
        CatalogItem, CatalogItem.id == BundleAssignment.bundle_id).join(
        ProgramAssignment, ProgramAssignment.id == BundleAssignment.instance_id).join(
        ManagedBot, ManagedBot.id == ProgramAssignment.bot_id).where(
            ProgramAssignment.id == state.instance_id, ManagedBot.id == state.bot_id,
            ProgramAssignment.ended_at.is_(None), ManagedBot.status == "active",
            ManagedBot.program_id == ProgramAssignment.program_id,
            CatalogItem.program_id == ProgramAssignment.program_id,
            *current_assignment_conditions()).limit(1))
    if available is None:
        return False
    newer = await session.scalar(select(InboxEvent.id).where(
        InboxEvent.bot_id == state.bot_id, InboxEvent.actor_telegram_id == state.telegram_user_id,
        InboxEvent.source_key.like("client:%"), InboxEvent.status.in_(["pending", "processing"]),
        InboxEvent.created_at > state.last_activity_at).limit(1))
    return newer is None


async def eligible(session: AsyncSession, settings: Settings, row: Outbox, payload: dict) -> bool:
    """Recheck immediately before dispatch; an already-dispatched HTTP request cannot be recalled."""
    state = await session.get(BuyerNotificationState, row.notification_state_id,
                              populate_existing=True) if row.notification_state_id else None
    return bool(state and isinstance(payload, dict) and row.notification_generation == state.generation
                and row.bot_id == state.bot_id and row.chat_id == state.telegram_user_id
                and row.method == "sendMessage" and type(payload.get("chat_id")) is int
                and payload["chat_id"] == state.telegram_user_id
                and await _eligible_state(session, settings, state))


async def tick(sessions: async_sessionmaker[AsyncSession], settings: Settings, keyring: TokenKeyring) -> bool:
    """Consume one due timer, including timers with no usable content; caller gates Hello pressure."""
    async with sessions() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout = '2000'"))
        state = await session.scalar(select(BuyerNotificationState).where(
            BuyerNotificationState.due_at <= utcnow()).order_by(
                BuyerNotificationState.due_at, BuyerNotificationState.id).limit(1)
            .with_for_update(skip_locked=True))
        if state is None:
            return False
        state.due_at = None
        if await _eligible_state(session, settings, state):
            payload = {
                "chat_id": state.telegram_user_id,
                "text": "Продолжим просмотр? 👀 Ваша подборка кружков ждёт.",
                "reply_markup": {"inline_keyboard": [
                    [{"text": "Открыть каталог", "callback_data": "buyer:catalog"}],
                    [{"text": "Больше не напоминать", "callback_data": "notice:off"}],
                ]},
            }
            await session.execute(insert(Outbox).values(
                bot_id=state.bot_id, chat_id=state.telegram_user_id, method="sendMessage",
                notification_state_id=state.id, notification_generation=state.generation,
                payload_ciphertext=keyring.encrypt(json.dumps(payload)),
            ).on_conflict_do_nothing(index_elements=["notification_state_id", "notification_generation"]))
        return True
