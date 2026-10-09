from __future__ import annotations

import importlib.util
import os
import uuid
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")
async def test_daily_statistics_preserve_counts_and_estimate_groups() -> None:
    path = Path(__file__).parents[1] / "alembic/versions/0056_dashboard_history_statistics.py"
    spec = importlib.util.spec_from_file_location("daily_statistics_migration", path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    schema = "daily_statistics_" + uuid.uuid4().hex
    engine = create_async_engine(os.environ["WELCOME_TEST_DATABASE_URL"],
        connect_args={"server_settings": {"search_path": schema}})

    def apply(connection: Any, method: str) -> None:
        setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        getattr(migration, method)()

    query = (
        "SELECT date(timezone('Europe/Minsk',created_at)),status,version_id,count(*) "
        "FROM flow_delivery GROUP BY 1,2,3"
    )
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.execute(text(
                "CREATE TABLE flow_delivery (created_at timestamptz,status text,version_id bigint)"
            ))
            await connection.execute(text(
                "INSERT INTO flow_delivery SELECT '2026-10-01 22:00+00'::timestamptz "
                "+(i%3)*interval '1 day'+i*interval '1 microsecond','completed',i%3 "
                "FROM generate_series(1,3000) i"
            ))
            before = (await connection.execute(text(query))).all()
            await connection.run_sync(apply, "upgrade")
            await connection.run_sync(apply, "upgrade")
            after = (await connection.execute(text(query))).all()
            assert sorted(before) == sorted(after) and sum(row[3] for row in after) == 3000
            plan = (await connection.scalar(text("EXPLAIN (FORMAT JSON) " + query)))[0]
            assert plan["Plan"]["Plan Rows"] <= 10 * len(after)
            await connection.run_sync(apply, "downgrade")
            await connection.run_sync(apply, "downgrade")
            assert await connection.scalar(text(
                "SELECT count(*) FROM pg_statistic_ext WHERE stxnamespace=to_regnamespace(:schema)"
            ), {"schema": schema}) == 0
            assert sorted((await connection.execute(text(query))).all()) == sorted(before)
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
