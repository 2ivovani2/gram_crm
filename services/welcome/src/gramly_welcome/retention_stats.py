"""Compact exact contact counts and live-plus-archived numeric histories."""
from __future__ import annotations

import hashlib
import hmac
from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import case, exists, func, literal, select, union_all
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import ScalarSelect, Subquery

from .models import (
    Contact,
    ContactRegistry,
    ContactRegistryCounter,
    ContactRegistryState,
    ContentFlow,
    ContentFlowVersion,
    DeliveryHistoryDaily,
    DeliveryOperation,
    DeliveryOperationHistoryDaily,
    FlowDelivery,
    GreetingDelivery,
    JoinRequest,
    LegacyHistoryDaily,
    ManagedBot,
)


def contact_digest(key: str, bot_telegram_id: int, telegram_id: int) -> bytes:
    if len(key.encode()) < 32:
        raise ValueError("Contact registry requires a stable secret of at least 32 bytes")
    return hmac.digest(key.encode(), f"gramly-contact:v1:{bot_telegram_id}:{telegram_id}".encode(), "sha256")


async def _registry_state(session: AsyncSession, key: str) -> ContactRegistryState:
    contact_digest(key, 0, 0)
    fingerprint = hashlib.sha256(key.encode()).hexdigest()
    await session.execute(insert(ContactRegistryState).values(
        id=1, key_fingerprint=fingerprint, cursor=0, complete=False,
    ).on_conflict_do_nothing())
    state = await session.get(ContactRegistryState, 1)
    if state is None or not hmac.compare_digest(state.key_fingerprint, fingerprint):
        raise ValueError("Contact registry key changed; counting and cleanup must stop")
    return state


async def registry_ready(session: AsyncSession, key: str) -> bool:
    if not key:
        return False
    state = await session.get(ContactRegistryState, 1)
    return bool(state and state.complete and hmac.compare_digest(
        state.key_fingerprint, hashlib.sha256(key.encode()).hexdigest(),
    ))


async def register_contacts(
    session: AsyncSession, rows: list[tuple[int, int, datetime]], key: str,
) -> int:
    """Caller commits identities and counters together; duplicate pairs do not increment."""
    if not rows:
        return 0
    await _registry_state(session, key)
    entries = {contact_digest(key, bot, user): {
        "digest": contact_digest(key, bot, user), "bot_telegram_id": bot, "first_seen_at": seen,
    } for bot, user, seen in rows}
    added = list(await session.scalars(insert(ContactRegistry).values(list(entries.values()))
        .on_conflict_do_nothing().returning(ContactRegistry.bot_telegram_id)))
    counts = Counter(added)
    if counts:
        statement = insert(ContactRegistryCounter).values([
            {"bot_telegram_id": bot, "registered": count} for bot, count in sorted(counts.items())
        ])
        await session.execute(statement.on_conflict_do_update(
            index_elements=[ContactRegistryCounter.bot_telegram_id],
            set_={"registered": ContactRegistryCounter.registered + statement.excluded.registered},
        ))
    return len(added)


async def backfill_contact_registry(session: AsyncSession, key: str, limit: int = 1000) -> int:
    """Seek one small batch; cleanup stays disabled until the complete initial pass."""
    state = await _registry_state(session, key)
    await session.refresh(state, with_for_update=True)
    rows = (await session.execute(select(
        Contact.id, ManagedBot.telegram_id, Contact.telegram_id, Contact.first_seen_at,
    ).join(ManagedBot, ManagedBot.id == Contact.bot_id)
        .where(Contact.id > state.cursor).order_by(Contact.id).limit(limit))).all()
    if not rows:
        state.complete = True
        return 0
    await register_contacts(session, [(bot, user, seen) for _, bot, user, seen in rows], key)
    state.cursor = rows[-1][0]
    return len(rows)


def contacts_ever_query(owner_id: int | None = None) -> ScalarSelect[int]:
    statement = select(func.coalesce(func.sum(ContactRegistryCounter.registered), 0))
    if owner_id is not None:
        statement = statement.where(ContactRegistryCounter.bot_telegram_id.in_(
            select(ManagedBot.telegram_id).where(ManagedBot.owner_id == owner_id),
        ))
    return statement.scalar_subquery()


def delivery_history(
    since: datetime | None = None, until: datetime | None = None, *, include_expired: bool = False,
    owner_id: int | None = None,
) -> Subquery:
    """One count per live chain plus permanent numeric bins (Minsk days)."""
    expired = FlowDelivery.retention_expired_window | exists(select(DeliveryOperation.id).where(
        DeliveryOperation.flow_delivery_id == FlowDelivery.id,
        DeliveryOperation.error == "join_request_window_expired",
    )) if include_expired else literal(False)
    live = select(
        FlowDelivery.bot_id, func.coalesce(FlowDelivery.channel_id, 0).label("channel_id"), FlowDelivery.version_id,
        func.date(func.timezone("Europe/Minsk", FlowDelivery.created_at)).label("day"),
        FlowDelivery.status, literal(1).label("count"), ContentFlow.kind,
        case((expired, 1), else_=0).label("expired_window_count"),
    ).join(ContentFlowVersion, ContentFlowVersion.id == FlowDelivery.version_id)
    live = live.join(ContentFlow, ContentFlow.id == ContentFlowVersion.flow_id)
    archived = select(
        DeliveryHistoryDaily.bot_id, DeliveryHistoryDaily.channel_id, DeliveryHistoryDaily.version_id,
        DeliveryHistoryDaily.day, DeliveryHistoryDaily.status, DeliveryHistoryDaily.count,
        DeliveryHistoryDaily.kind, DeliveryHistoryDaily.expired_window_count,
    )
    if owner_id is not None:
        owned_bots = select(ManagedBot.id).where(ManagedBot.owner_id == owner_id)
        live = live.where(FlowDelivery.bot_id.in_(owned_bots))
        archived = archived.where(DeliveryHistoryDaily.bot_id.in_(owned_bots))
    if since is not None:
        live = live.where(FlowDelivery.created_at >= since)
        archived = archived.where(DeliveryHistoryDaily.day >= since.astimezone(ZoneInfo("Europe/Minsk")).date())
    if until is not None:
        live = live.where(FlowDelivery.created_at < until)
        archived = archived.where(DeliveryHistoryDaily.day <= (until-timedelta(microseconds=1)).astimezone(ZoneInfo("Europe/Minsk")).date())
    return union_all(live, archived).subquery("delivery_history")


def operation_history(
    since: datetime | None = None, until: datetime | None = None, *, owner_id: int | None = None,
) -> Subquery:
    live = select(
        FlowDelivery.bot_id, func.coalesce(FlowDelivery.channel_id, 0).label("channel_id"), FlowDelivery.version_id,
        func.date(func.timezone("Europe/Minsk", FlowDelivery.created_at)).label("day"),
        DeliveryOperation.status, literal(1).label("count"),
    ).join(FlowDelivery, FlowDelivery.id == DeliveryOperation.flow_delivery_id)
    archived = select(
        DeliveryOperationHistoryDaily.bot_id, DeliveryOperationHistoryDaily.channel_id,
        DeliveryOperationHistoryDaily.version_id, DeliveryOperationHistoryDaily.day,
        DeliveryOperationHistoryDaily.status, DeliveryOperationHistoryDaily.count,
    )
    if owner_id is not None:
        owned_bots = select(ManagedBot.id).where(ManagedBot.owner_id == owner_id)
        live = live.where(FlowDelivery.bot_id.in_(owned_bots))
        archived = archived.where(DeliveryOperationHistoryDaily.bot_id.in_(owned_bots))
    if since is not None:
        live = live.where(FlowDelivery.created_at >= since)
        archived = archived.where(DeliveryOperationHistoryDaily.day >= since.astimezone(ZoneInfo("Europe/Minsk")).date())
    if until is not None:
        live = live.where(FlowDelivery.created_at < until)
        archived = archived.where(DeliveryOperationHistoryDaily.day <= (until-timedelta(microseconds=1)).astimezone(ZoneInfo("Europe/Minsk")).date())
    return union_all(live, archived).subquery("operation_history")


def legacy_history(source_kind: str) -> Subquery:
    if source_kind not in {"greeting_delivery", "join_request"}:
        raise ValueError("Unsupported legacy history")
    model: type[GreetingDelivery] | type[JoinRequest] = GreetingDelivery if source_kind == "greeting_delivery" else JoinRequest
    return union_all(select(model.bot_id, model.status, literal(1).label("count")), select(
        LegacyHistoryDaily.bot_id, LegacyHistoryDaily.status, LegacyHistoryDaily.count,
    ).where(LegacyHistoryDaily.source_kind == source_kind)).subquery("legacy_history")
