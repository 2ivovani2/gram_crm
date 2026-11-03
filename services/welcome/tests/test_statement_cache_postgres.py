from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from gramly_welcome.config import Settings
from gramly_welcome.db import build_engine

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="PostgreSQL test database required")


@pytest.mark.parametrize("cache_size", [0, 100])
async def test_cache_opt_in_reuses_statements_with_fresh_bindings_and_custom_plans(
    cache_size: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert DATABASE_URL
    monkeypatch.delenv("WELCOME_DATABASE_PREPARED_STATEMENT_CACHE_SIZE", raising=False)
    settings = Settings(database_url=DATABASE_URL)
    assert settings.database_prepared_statement_cache_size == 0
    engine = build_engine(settings.model_copy(update={
        "database_prepared_statement_cache_size": cache_size,
    }))
    query = text("SELECT CAST(:value AS integer) /* webhook_binding_contract */")
    try:
        async with engine.connect() as connection:
            values = [await connection.scalar(query, {"value": i}) for i in range(12)]
            assert values == list(range(12))
            prepared = (await connection.execute(text(
                "SELECT generic_plans,custom_plans FROM pg_prepared_statements "
                "WHERE statement LIKE :pattern"
            ), {"pattern": "%/* webhook_binding_contract */%"})).one_or_none()
            if cache_size:
                assert prepared is not None
                assert prepared.generic_plans == 0 and prepared.custom_plans == 12
                assert await connection.scalar(text("SHOW plan_cache_mode")) == "force_custom_plan"
            else:
                assert prepared is None
                assert await connection.scalar(text("SHOW plan_cache_mode")) == "auto"
    finally:
        await engine.dispose()
