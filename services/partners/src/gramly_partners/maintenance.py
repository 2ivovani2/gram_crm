"""Bounded technical retention and shared read-only report snapshots; no financial pruning."""
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from time import monotonic
from typing import Literal

from fastapi import HTTPException
from sqlalchemy import DateTime, String, and_, delete, event, func, literal, or_, select, text, union_all
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, InboxEvent, Outbox, WebSession, utcnow


class ReportSnapshot(Base):
    __tablename__ = "partners_report_snapshot"
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    parameters: Mapped[dict] = mapped_column(JSONB, default=dict)
    payload: Mapped[dict | None] = mapped_column(JSONB)
    collected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


async def cached_report(session: AsyncSession, key: str, parameters: dict,
                        collect: Callable[[], Awaitable[dict]], *, ttl_seconds: int = 30) -> dict:
    """Only the read-only HTTP/diagnostics caller commits; never commit a caller's financial transaction."""
    now = utcnow()
    row = await session.get(ReportSnapshot, key, populate_existing=True)

    def previous(*, stale: bool) -> dict:
        if row is None or row.payload is None or row.parameters != parameters or row.collected_at is None:
            raise HTTPException(503, "Статистика временно недоступна. Повторите загрузку.",
                                headers={"Retry-After": "2"})
        return {**row.payload, "collected_at": row.collected_at.isoformat(), "stale": stale}

    if row and row.parameters == parameters and row.payload is not None and row.collected_at is not None:
        if row.collected_at > now - timedelta(seconds=ttl_seconds):
            return previous(stale=False)
    if row and row.retry_after > now:
        return previous(stale=True)
    locked = await session.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
                                  {"key": "partners:report:refresh"})
    if not locked:
        return previous(stale=True)
    locked = await session.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
                                  {"key": "partners:report:" + key})
    if not locked:
        return previous(stale=True)
    # Another replica may have committed between our initial read and acquiring the lock.
    row = await session.get(ReportSnapshot, key, populate_existing=True)
    if (row and row.parameters == parameters and row.payload is not None and row.collected_at is not None
            and row.collected_at > now - timedelta(seconds=ttl_seconds)):
        return previous(stale=False)
    if row and row.retry_after > now:
        return previous(stale=True)
    if row is None:
        row = ReportSnapshot(key=key, parameters=parameters, retry_after=now)
        session.add(row)
        await session.flush()
    try:
        async with session.begin_nested():
            connection = (await session.connection()).sync_connection
            deadline = monotonic() + 2

            def limit_query(_conn, cursor, _statement, _parameters, _context, _many):
                remaining = int((deadline - monotonic()) * 1000)
                if remaining <= 0:
                    raise TimeoutError
                # Server cancellation preserves the savepoint; cancelling asyncpg invalidates its transaction.
                cursor.execute(f"SET LOCAL statement_timeout = '{min(1500, remaining)}ms'")

            event.listen(connection, "before_cursor_execute", limit_query)
            try:
                payload = await collect()
            finally:
                event.remove(connection, "before_cursor_execute", limit_query)
    except (SQLAlchemyError, TimeoutError):
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        row.retry_after = utcnow() + timedelta(seconds=30)
        return previous(stale=True)
    await session.execute(text("SET LOCAL statement_timeout = '2s'"))
    row.parameters, row.payload, row.collected_at = parameters, payload, utcnow()
    row.retry_after = row.collected_at
    return previous(stale=False)


async def terminal_metrics(session: AsyncSession) -> dict:
    async def collect() -> dict:
        queries = [select(literal(name).label("queue"), model.status, func.count().label("count"))
                   .where(model.status.in_(["dead", "unknown"])).group_by(model.status)
                   for name, model in (("inbox", InboxEvent), ("outbox", Outbox))]
        result = {"inbox": {"dead": 0, "unknown": 0}, "outbox": {"dead": 0, "unknown": 0}}
        for name, status, count in (await session.execute(union_all(*queries))).all():
            result[name][status] = count
        return result

    return await cached_report(session, "diagnostics:terminal", {}, collect, ttl_seconds=300)


async def cleanup_tick(sessions: async_sessionmaker[AsyncSession], queue: Literal["inbox", "outbox", "sessions"]) -> int:
    """Delete one indexed <=1000-row batch in its own transaction; caller gates pressure and cadence."""
    now = utcnow()
    if queue == "inbox":
        model = InboxEvent
        safe = (model.status == "done", model.finished_at < now - timedelta(days=180),
                model.lease_token.is_(None), model.lease_until.is_(None))
        candidates = select(model.id).where(*safe).order_by(model.finished_at, model.id).limit(1000)
    elif queue == "outbox":
        model = Outbox
        cutoff = now - timedelta(days=30)
        common = (model.lease_token.is_(None), model.lease_until.is_(None))
        sent = select(model.id).where(model.status == "sent", model.sent_at < cutoff, *common).order_by(
            model.sent_at, model.id).limit(1000).subquery()
        cancelled = select(model.id).where(model.status == "cancelled", model.created_at < cutoff,
                                          *common).order_by(model.created_at, model.id).limit(1000).subquery()
        bounded = union_all(select(sent.c.id), select(cancelled.c.id)).subquery()
        safe = or_(and_(model.status == "sent", model.sent_at < cutoff),
                   and_(model.status == "cancelled", model.created_at < cutoff))
        candidates = select(model.id).where(model.id.in_(select(bounded.c.id)), safe, *common).order_by(
            model.id).limit(1000)
    elif queue == "sessions":
        model = WebSession
        candidates = select(model.token_hash.label("id")).where(
            model.expires_at < now - timedelta(days=1)).order_by(model.expires_at, model.token_hash).limit(1000)
    else:
        raise ValueError("Unknown Partners technical queue")
    identifier = model.token_hash if queue == "sessions" else model.id
    candidates = candidates.with_for_update(skip_locked=True).cte("retention_batch")
    async with sessions() as session, session.begin():
        await session.execute(text("SET LOCAL lock_timeout = '100ms'"))
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        removed = (await session.scalars(delete(model).where(identifier.in_(select(candidates.c.id)))
                                        .returning(identifier))).all()
        return len(removed)
