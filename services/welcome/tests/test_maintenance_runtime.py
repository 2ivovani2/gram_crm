from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, text
from sqlalchemy.dialects import postgresql

from gramly_welcome import maintenance
from gramly_welcome.models import EventLog, InboxEvent


async def test_maintenance_commits_reconciliation_before_failed_retention_and_ddl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    scheduler_locked = False
    transaction_id = 0

    class Session:
        transaction_id: int = 0
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        def begin(self) -> Any:
            session = self

            class Transaction:
                async def __aenter__(self) -> None:
                    nonlocal transaction_id
                    transaction_id += 1
                    session.transaction_id = transaction_id
                    events.append(f"begin:{transaction_id}")

                async def __aexit__(self, exc_type: Any, *_: object) -> None:
                    nonlocal scheduler_locked
                    scheduler_locked = False
                    events.append(f"{'rollback' if exc_type else 'commit'}:{session.transaction_id}")

            return Transaction()

        async def execute(self, statement: Any) -> Any:
            nonlocal scheduler_locked
            sql = str(statement)
            events.append(sql)
            if sql.startswith("SELECT inbox_source.source_key"):
                scheduler_locked = True
            if sql.startswith("DELETE"):
                assert not scheduler_locked, "Scheduler locks retained during cleanup"
                if sql.startswith("DELETE FROM inbox_event"):
                    raise TimeoutError("Blocked cleanup")
            if "DO $$" in sql:
                assert not scheduler_locked
                raise TimeoutError("Blocked partition DDL")
            return SimpleNamespace(rowcount=0)

    snapshot = AsyncMock()
    monkeypatch.setattr(maintenance, "independent_session", Session)
    monkeypatch.setattr(maintenance, "ensure_weekly_snapshot", snapshot)
    monkeypatch.setattr(maintenance, "get_settings", lambda: SimpleNamespace(
        raw_event_retention_days=7, technical_retention_days=90,
    ))

    await maintenance.reconcile_inbox_sources()
    await maintenance._batches("inbox_event", delete(InboxEvent))
    await maintenance._batches("event_log", delete(EventLog))
    with pytest.raises(TimeoutError):
        await maintenance._transaction(text(maintenance.PARTITION_MAINTENANCE_SQL))

    first_delete = next(index for index, item in enumerate(events) if item.startswith("DELETE"))
    assert events.index("commit:1") < first_delete
    assert events[:3] == ["begin:1", "SET LOCAL lock_timeout = '1s'", "SET LOCAL statement_timeout = '2s'"]
    assert any(item.startswith("DELETE FROM event_log") for item in events)
    ddl = next(index for index, item in enumerate(events) if "DO $$" in item)
    assert events[ddl - 3].startswith("begin:")
    assert events[-1].startswith("rollback:")


async def test_retention_is_bounded_per_commit_and_per_run(monkeypatch: pytest.MonkeyPatch) -> None:
    execute = AsyncMock(return_value=maintenance.RETENTION_BATCH_SIZE)
    monkeypatch.setattr(maintenance, "_transaction", execute)
    statement = delete(EventLog).where(EventLog.id.in_(maintenance._ids(EventLog.id)))
    await maintenance._batches("event_log", statement)
    assert execute.await_count == maintenance.RETENTION_BATCHES
    sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))  # type: ignore[no-untyped-call]
    assert f"LIMIT {maintenance.RETENTION_BATCH_SIZE}" in sql
    assert "FOR UPDATE SKIP LOCKED" in sql


def test_canary_uses_one_small_batch_without_changing_time_budgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    monkeypatch.setattr(sys, "argv", ["maintenance", "--canary"])
    monkeypatch.setattr(maintenance, "RETENTION_BATCH_SIZE", 1000)
    monkeypatch.setattr(maintenance, "RETENTION_BATCHES", 5)

    def run(coroutine: Any) -> None:
        coroutine.close()
        assert maintenance.RETENTION_BATCH_SIZE == 10
        assert maintenance.RETENTION_BATCHES == 1
        assert maintenance.RUN_SECONDS == 45
        assert "LIMIT 10 FOR UPDATE SKIP LOCKED" in str(
            maintenance.daily_statements(datetime.now(UTC))["job_receipt"]
        )

    monkeypatch.setattr(asyncio, "run", run)
    maintenance.run()


@pytest.mark.parametrize("requested,expected_window", [(2,50), (31,50), (200,200), (1000,500)])
async def test_operation_backoff_bounds_dependency_probes(requested: int, expected_window: int) -> None:
    from gramly_welcome.retention_cleanup import archive_batch

    row = {"removed": 0, "scanned": 0, "last_at": None, "last_id": None}
    execute = AsyncMock(return_value=SimpleNamespace(mappings=lambda: SimpleNamespace(one=lambda: row)))
    session: Any = SimpleNamespace(execute=execute)
    assert await archive_batch(session, "operations", datetime.now(UTC), limit=requested) == 0
    assert execute.await_args is not None
    assert execute.await_args.args[1]["scan_limit"] == expected_window
