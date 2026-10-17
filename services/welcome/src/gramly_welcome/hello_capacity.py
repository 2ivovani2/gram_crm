"""Cheap Hello-first admission control; session-health checks remain independent."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, text
from sqlalchemy.orm import aliased
from sqlalchemy.sql import Select

from .db import independent_session
from .metrics import VIEW_HELLO_PAUSED
from .models import (
    ClientMessage,
    DeliveryOperation,
    GreetingDelivery,
    InboxEvent,
    InboxSource,
    JoinRequest,
    JoinRequestActivation,
    OwnerReply,
)
from .queue_metrics import diagnostic_redis

_STATE = """
local now = tonumber(redis.call('TIME')[1])
if ARGV[1] == '1' then
  redis.call('SET', KEYS[1], '1', 'EX', 180)
  redis.call('DEL', KEYS[2])
  return 0
end
if redis.call('EXISTS', KEYS[1]) == 0 then return 1 end
local since = tonumber(redis.call('GET', KEYS[2]) or '0')
if since == 0 then redis.call('SET', KEYS[2], now, 'EX', 180); return 0 end
if now - since < 60 then return 0 end
redis.call('DEL', KEYS[1], KEYS[2])
return 1
"""


async def hello_is_delayed() -> bool:
    cutoff = datetime.now(UTC) - timedelta(seconds=5)
    async with asyncio.timeout(2.5), independent_session() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        await session.execute(text("SET LOCAL lock_timeout = '1s'"))
        # EXISTS stops at the first overdue row; completed history is irrelevant.
        queries: list[Select[Any]] = [
            select(InboxSource.source_key).where(
                InboxSource.source_key.not_in(("view", "interface")),
                InboxSource.pending_count > 0, InboxSource.next_available_at < cutoff,
            ),
            select(InboxEvent.id).where(
                InboxEvent.bot_id.is_(None), InboxEvent.source_key == "interface",
                InboxEvent.status.in_(("pending", "retry", "processing")),
                InboxEvent.received_at < cutoff,
            ),
            select(OwnerReply.update_id).where(or_(
                and_(OwnerReply.status.in_(("pending", "retry")), OwnerReply.available_at < cutoff),
                and_(OwnerReply.status == "sending", OwnerReply.lease_expires_at < cutoff),
            )),
            select(InboxEvent.id).where(
                InboxEvent.bot_id.is_not(None), InboxEvent.source_key != "view",
                InboxEvent.status == "processing", InboxEvent.lease_expires_at < cutoff,
            ),
        ]
        for model, statuses in (
            (ClientMessage, ("scheduled", "retry")),
            (DeliveryOperation, ("scheduled", "retry")),
            (GreetingDelivery, ("scheduled", "retry")),
            (JoinRequest, ("scheduled",)),
            (JoinRequestActivation, ("pending",)),
        ):
            due = and_(model.status.in_(statuses), model.due_at < cutoff)
            if model is DeliveryOperation:
                dependency = aliased(DeliveryOperation)
                dependency_sent = (select(dependency.id).where(
                    dependency.id == DeliveryOperation.depends_on_operation_id,
                    dependency.status == "sent",
                ).correlate(DeliveryOperation).exists())
                due = and_(due, or_(DeliveryOperation.depends_on_operation_id.is_(None), dependency_sent))
            queries.append(select(model.id).where(or_(
                due, and_(model.status == "processing", model.lease_expires_at < cutoff),
            )))
        for query in queries:
            if await session.scalar(select(query.exists())):
                return True
    return False


async def view_capacity_available(redis: Any = None) -> bool:
    owned = redis is None
    redis = redis if redis is not None else diagnostic_redis()
    try:
        sample = await redis.get("welcome:hello:pressure")
        if sample is None:
            if not await redis.set("welcome:hello:pressure-lock", "1", nx=True, ex=3):
                VIEW_HELLO_PAUSED.set(1)
                return False
            delayed = await hello_is_delayed()
            await redis.set("welcome:hello:pressure", json.dumps(delayed), ex=3)
        else:
            delayed = bool(json.loads(sample))
        allowed = bool(await redis.eval(_STATE, 2, "welcome:view:hello-paused", "welcome:view:hello-healthy", "1" if delayed else "0"))
    except Exception:
        # Failed diagnostics are not evidence that Hello has spare capacity.
        allowed = False
    finally:
        if owned:
            await redis.aclose()
    VIEW_HELLO_PAUSED.set(not allowed)
    return allowed
