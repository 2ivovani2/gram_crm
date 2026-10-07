from __future__ import annotations

import importlib.util
import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from gramly_welcome.models import Base, Contact, FeatureFlag, ManagedBot, Owner
from gramly_welcome.retention_stats import register_contacts
from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

pytestmark = pytest.mark.skipif(
    not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="Isolated PostgreSQL required",
)
KEY = "isolated-retention-gate-stable-secret-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["budget", "unsafe_guard", "unavailable_guard", "batch_limit"])
async def test_reverification_invalidates_complete_checkpoint_until_all_new_contacts_checked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stop: str,
) -> None:
    schema = "retention_gate_" + uuid.uuid4().hex
    url = os.environ["WELCOME_TEST_DATABASE_URL"]
    admin = create_async_engine(url)
    async with admin.begin() as connection:
        await connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv("RETENTION_GATE_MODE", "seed")
    monkeypatch.setenv("RETENTION_GATE_REVISION", "a" * 40)
    monkeypatch.setenv("RETENTION_RESTORE_PROOF", json.dumps({"passed": True, "sha256": "b" * 64}))
    spec = importlib.util.spec_from_file_location(
        "retention_gates_test", Path(__file__).parents[1] / "retention_release_gates.py",
    )
    assert spec and spec.loader
    gates = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gates)
    monkeypatch.setattr(gates, "session_factory", factory)
    monkeypatch.setattr(gates, "get_settings", lambda: SimpleNamespace(contact_registry_hmac_key=KEY))
    safe = AsyncMock(return_value=True)
    monkeypatch.setattr(gates, "cleanup_safe", safe)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with factory() as session, session.begin():
            owner = Owner(telegram_id=123)
            session.add(owner)
            await session.flush()
            bot = ManagedBot(owner_id=owner.id, public_id=uuid.uuid4(), telegram_id=999,
                             username="gate_test", display_name="Test", token_ciphertext="test",
                             webhook_secret="test", path_secret="test", is_active=True)
            session.add(bot)
            session.add(FeatureFlag(key="history_cleanup", enabled=False, config={}))
            await session.flush()
            session.add(Contact(bot_id=bot.id, telegram_id=1))
        await gates.main()
        gates.MODE = "verify"
        await gates.main()
        assert json.loads(capsys.readouterr().out.splitlines()[-1])["complete"] is True

        # Late contacts must invalidate completion, even if a guard or budget
        # interrupts the new pass before its final exact counter reconciliation.
        batch_limit = 100 if stop == "batch_limit" else 5
        last_user = batch_limit * 1000 + 2
        now = datetime.now(UTC)
        async with factory() as session, session.begin():
            await session.execute(insert(Contact), [
                {"bot_id": bot.id, "telegram_id": user} for user in range(2, last_user + 1)
            ])
            for first in range(2, last_user + 1, 1000):
                await register_contacts(session, [
                    (bot.telegram_id, user, now) for user in range(first, min(first + 1000, last_user + 1))
                ], KEY)
        safe.reset_mock()
        clock = gates.monotonic
        if stop == "budget":
            ticks = iter([0] * 7 + [42])
            monkeypatch.setattr(gates, "monotonic", lambda: next(ticks, 42))
        elif stop == "batch_limit":
            monkeypatch.setattr(gates, "monotonic", lambda: 0)
        else:
            safe.side_effect = [True, False if stop == "unsafe_guard" else TimeoutError()]
        await gates.main()
        summary = json.loads(capsys.readouterr().out)
        assert summary["batches"] == batch_limit and summary["processed"] == batch_limit * 1000
        assert summary["complete"] is False
        assert summary.get("guard_paused", False) == (stop in {"unsafe_guard", "unavailable_guard"})
        assert safe.await_count == (20 if stop == "batch_limit" else 1 if stop == "budget" else 2)
        guard_calls = safe.await_count
        monkeypatch.setattr(gates, "monotonic", clock)
        safe.side_effect = None
        async with factory() as session:
            flag = await session.get(FeatureFlag, "history_cleanup")
            assert flag and not flag.enabled and not flag.config["registry_verified"]
            checkpoint = flag.config["registry_reconciliation"]
            assert not checkpoint["complete"]
            assert await session.scalar(select(Contact.id).where(Contact.id > checkpoint["cursor"]).limit(1))

        gates.MODE = "enable"
        with pytest.raises(AssertionError, match="Verification gates incomplete"):
            await gates.main()
        assert safe.await_count == guard_calls
        gates.MODE = "verify"
        await gates.main()
        summary = json.loads(capsys.readouterr().out)
        assert summary["processed"] == 1 and summary["complete"] is True
        async with factory() as session:
            flag = await session.get(FeatureFlag, "history_cleanup")
            assert flag and flag.config["registry_verified"] and not flag.enabled
        gates.MODE = "enable"
        safe.return_value = False
        with pytest.raises(AssertionError, match="guard is unavailable or unsafe"):
            await gates.main()
        async with factory() as session:
            flag = await session.get(FeatureFlag, "history_cleanup")
            assert flag and not flag.enabled
        safe.return_value = True
        await gates.main()
        assert json.loads(capsys.readouterr().out)["cleanup_enabled"] is True
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        await admin.dispose()
