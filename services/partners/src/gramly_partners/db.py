import time
from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import AsyncAdaptedQueuePool

from .config import Settings
from .metrics import DB_ACQUIRE, instrument_engine


class MeasuredPool(AsyncAdaptedQueuePool):
    def _do_get(self):
        started, status = time.perf_counter(), "success"
        try:
            return super()._do_get()
        except BaseException:
            status = "error"
            raise
        finally:
            DB_ACQUIRE.labels(status).observe(time.perf_counter() - started)


def build_engine(settings: Settings) -> AsyncEngine:
    engine = create_async_engine(
        settings.database_url, pool_pre_ping=True, hide_parameters=True, poolclass=MeasuredPool,
        pool_size=settings.database_pool_size, max_overflow=0, pool_timeout=5, pool_recycle=1800,
        connect_args={"timeout": 5, "command_timeout": 5, "prepared_statement_cache_size": 0,
                      "server_settings": {"plan_cache_mode": "force_custom_plan"}},
    )
    instrument_engine(engine.sync_engine)
    return engine


def build_session_factory(settings: Settings) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(build_engine(settings), expire_on_commit=False, info={"transport_settings": settings})


async def session_dependency(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessions() as session:
        yield session


@event.listens_for(Session, "before_flush")
def pin_interface_origin(session, flush_context, instances):
    settings = session.info.get("transport_settings")
    if not settings or not settings.circles_enabled:
        return
    from .circles_models import Order, RandomSpin
    from .models import InboxEvent, Outbox
    for row in session.new:
        if isinstance(row, (InboxEvent, Outbox, Order, RandomSpin)) and row.interface_bot_id is None:
            if not isinstance(row, (InboxEvent, Outbox)) or row.bot_id is None:
                row.interface_bot_id = session.info.get("interface_origin", settings.interface_bot_id)
