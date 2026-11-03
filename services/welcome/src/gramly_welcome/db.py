from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from functools import lru_cache

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from .config import Settings, get_settings


def database_failure_category(exc: Exception) -> str:
    """Classify driver SQLSTATE without logging SQL, parameters or provider text."""
    if not isinstance(exc, DBAPIError):
        return "not_database_error"
    categories = {"57014": "query_cancelled", "55P03": "lock_unavailable", "40P01": "deadlock",
                  "40001": "serialization_failure"}
    for driver_error in (exc.orig, getattr(exc.orig, "__cause__", None)):
        state = getattr(driver_error, "sqlstate", None) or getattr(driver_error, "pgcode", None)
        if isinstance(state, str) and state in categories:
            return categories[state]
        if isinstance(state, str) and len(state) == 5 and state.startswith("08"):
            return "connection_error"
    return "other_database_error"


def build_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        settings.database_url,
        pool_pre_ping=True,
        hide_parameters=True,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        pool_recycle=1800,
        pool_timeout=5,
        connect_args={
            "timeout": 5,
            "command_timeout": 30,
            "prepared_statement_cache_size": settings.database_prepared_statement_cache_size,
            # Keep parameter-specific plans for partial queue indexes.
            "server_settings": {"plan_cache_mode": "force_custom_plan"}
            if settings.database_prepared_statement_cache_size else {},
        },
    )


settings = get_settings()
engine = build_engine(settings)
execution_connection: ContextVar[AsyncConnection | None] = ContextVar("execution_connection", default=None)
owner_transaction: ContextVar[AsyncSession | None] = ContextVar("owner_transaction", default=None)


class ApplicationSession(AsyncSession):
    async def commit(self) -> None:
        if owner_transaction.get() is self:
            # Owner services share one bounded unit of work. Their existing
            # commit boundaries flush; only the action runner commits effects
            # together with its response intent and receipt.
            await self.flush()
        else:
            await super().commit()

    async def rollback(self) -> None:
        if owner_transaction.get() is self:
            raise RuntimeError("Owner action requested rollback")
        await super().rollback()


independent_session = async_sessionmaker(engine, class_=ApplicationSession, expire_on_commit=False)


@lru_cache
def owner_engine() -> AsyncEngine:
    current = get_settings()
    if not current.owner_database_url:
        if current.separate_owner_worker:
            raise RuntimeError("Owner worker requires WELCOME_OWNER_DATABASE_URL pointing to direct primary")
        return engine
    return build_engine(current.model_copy(update={
        "database_url": current.owner_database_url,
        "database_pool_size": current.owner_database_pool_size,
        "database_max_overflow": 0,
    }))


def owner_session() -> ApplicationSession:
    return ApplicationSession(owner_engine(), expire_on_commit=False)


@asynccontextmanager
async def session_factory() -> AsyncIterator[AsyncSession]:
    shared = owner_transaction.get()
    if shared is not None:
        # A caught service failure must not poison the action's outer transaction.
        async with shared.begin_nested():
            yield shared
    elif (connection := execution_connection.get()) is not None:
        async with ApplicationSession(bind=connection, expire_on_commit=False) as session:
            yield session
    else:
        async with independent_session() as session:
            yield session


async def session_dependency() -> AsyncIterator[AsyncSession]:
    async with session_factory() as session:
        yield session
