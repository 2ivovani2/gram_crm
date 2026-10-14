from __future__ import annotations

import importlib.util
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, insert, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome.admin_dashboard_metrics import dashboard_audience, high_activity_owner_ids
from gramly_welcome.audience import reachable_contacts
from gramly_welcome.models import Base, Contact, ContentFlow, ContentFlowVersion, ManagedBot, Owner


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")
async def test_covering_migration_preserves_exact_metrics_and_avoids_contact_heap() -> None:
    path = Path(__file__).parents[1] / "alembic/versions/0058_dashboard_contact_indexes.py"
    spec = importlib.util.spec_from_file_location("contact_index_migration", path)
    assert spec and spec.loader
    migration: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    schema = "contact_indexes_" + uuid.uuid4().hex
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"],
        connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)

    def apply(connection: Any, method: str) -> None:
        context = MigrationContext.configure(connection)
        migration.op = Operations(context)
        with context.begin_transaction():
            getattr(migration, method)()

    async def metrics() -> tuple[Any, ...]:
        async with sessions() as session:
            return (await dashboard_audience(session),
                    list(await session.scalars(high_activity_owner_ids(now))))

    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
            for name in ("ix_contact_weekly_dashboard", "ix_contact_reachable_dashboard"):
                await connection.execute(text("DROP INDEX " + name))
        async with sessions() as session, session.begin():
            session.add(Owner(id=1, telegram_id=1))
            await session.flush()
            session.add(ManagedBot(id=1, owner_id=1, public_id=uuid.uuid4(), telegram_id=2,
                display_name="Isolated", token_ciphertext="isolated", webhook_secret="isolated",
                path_secret="isolated", is_active=True))
            await session.flush()
            session.add(ContentFlow(id=1, bot_id=1, name="Isolated", kind="welcome"))
            await session.flush()
            session.add(ContentFlowVersion(id=1, flow_id=1, version=1, status="published", author_telegram_id=1))
            await session.execute(insert(Contact), [
                {"bot_id": 1, "telegram_id": i, "first_name": "x" * 120, "last_error": "x" * 400,
                 "first_seen_at": now - timedelta(days=1 if i % 20 == 0 else 30),
                 "bot_started": i % 100 == 0, "personal_dialog_started_at": now if i % 100 == 0 else None,
                 "consent_status": "blocked" if i % 300 == 0 else "active", "consented_at": now}
                for i in range(1, 20001)
            ])
        before = await metrics()
        for _ in range(2):
            async with engine.connect() as connection:
                await connection.run_sync(apply, "upgrade")
        assert await metrics() == before
        async with engine.connect() as connection:
            connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
            await connection.execute(text("VACUUM ANALYZE contact"))
        audience = select(func.count(Contact.id), func.count(func.distinct(Contact.telegram_id)),
                          func.count(func.distinct(ManagedBot.owner_id))).join(
            ManagedBot, ManagedBot.id == Contact.bot_id).where(*reachable_contacts())
        queries = ((audience, "ix_contact_reachable_dashboard"),
                   (high_activity_owner_ids(now), "ix_contact_weekly_dashboard"))
        async with sessions() as session, session.begin():
            await session.execute(text("SET LOCAL enable_nestloop=off"))
            for query, index in queries:
                sql = str(query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[no-untyped-call]
                plan = (await session.scalar(text("EXPLAIN (ANALYZE, FORMAT JSON) " + sql)))[0]["Plan"]
                def nodes(node: Any) -> list[Any]:
                    return [node, *(n for child in node.get("Plans", []) for n in nodes(child))]
                scans = [n for n in nodes(plan) if n.get("Index Name") == index]
                assert scans and all(n["Node Type"] == "Index Only Scan" and n["Heap Fetches"] == 0 for n in scans), (index, nodes(plan))
        for _ in range(2):
            async with engine.connect() as connection:
                await connection.run_sync(apply, "downgrade")
        assert await metrics() == before
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
