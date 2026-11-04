from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import Table, UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from gramly_welcome.config import Settings
from gramly_welcome.models import ManagedBot
from gramly_welcome.partners_registry import registered_bot

SECRET = "registry-test-secret-not-production-0001"


@pytest.mark.parametrize(("secret", "supplied"), [
    ("", ""), ("too-short", "too-short"), (SECRET, ""), (SECRET, "wrong-secret"), (SECRET, "не-ascii"),
])
async def test_registry_denies_before_querying_database(secret: str, supplied: str) -> None:
    execute, scalar = AsyncMock(), AsyncMock()
    session = cast(AsyncSession, SimpleNamespace(execute=execute, scalar=scalar))
    settings = Settings(partners_registry_secret=secret)
    with pytest.raises(HTTPException) as caught:
        await registered_bot(123456, session, settings, supplied)
    assert caught.value.status_code == 403
    execute.assert_not_awaited()
    scalar.assert_not_awaited()


@pytest.mark.parametrize("telegram_id", [0, -1, 2**63])
async def test_registry_rejects_out_of_range_identity(telegram_id: int) -> None:
    execute, scalar = AsyncMock(), AsyncMock()
    session = cast(AsyncSession, SimpleNamespace(execute=execute, scalar=scalar))
    with pytest.raises(HTTPException) as caught:
        await registered_bot(telegram_id, session, Settings(partners_registry_secret=SECRET), SECRET)
    assert caught.value.status_code == 400
    execute.assert_not_awaited()
    scalar.assert_not_awaited()


@pytest.mark.parametrize("found", [True, False])
async def test_registry_uses_bounded_indexed_read_only_existence_query(found: bool) -> None:
    execute, scalar = AsyncMock(), AsyncMock(return_value=found)
    session = cast(AsyncSession, SimpleNamespace(execute=execute, scalar=scalar))
    result = await registered_bot(123456, session, Settings(partners_registry_secret=SECRET), SECRET)
    assert result == {"registered": found}
    assert type(result["registered"]) is bool
    execute.assert_awaited_once()
    assert str(execute.call_args.args[0]) == "SET LOCAL statement_timeout='2s'"
    scalar.assert_awaited_once()
    statement = scalar.call_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
    sql = str(compiled).upper()
    assert "EXISTS" in sql and "MANAGED_BOT.TELEGRAM_ID =" in sql
    assert set(compiled.params.values()) == {123456}
    assert any(isinstance(constraint, UniqueConstraint) and list(constraint.columns.keys()) == ["telegram_id"]
               for constraint in cast(Table, ManagedBot.__table__).constraints)
    assert not any(operation in sql for operation in ("INSERT ", "UPDATE ", "DELETE ", "FOR UPDATE"))
