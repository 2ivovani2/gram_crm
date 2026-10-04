from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import owner_reply
from gramly_welcome.models import Base, OwnerAction, OwnerControlState, OwnerReply

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="PostgreSQL test database required")


@pytest.mark.parametrize("terminal", ["delivered", "blocked", "uncertain", "retry", "sending"])
async def test_late_ranked_snapshot_cannot_reclaim_terminal_reply(
    terminal: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert DATABASE_URL
    schema = "reply_claim_" + uuid.uuid4().hex
    key = 9000 + uuid.uuid4().int % 1_000_000
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(owner_reply, "owner_engine", lambda: engine)
    stale = None
    injected = False

    def gate(_connection: Any, _cursor: Any, statement: str, parameters: Any,
             _context: Any, _many: Any) -> tuple[str, Any]:
        nonlocal injected
        marker = "SELECT DISTINCT ON (owner_reply.actor_id)"
        if not injected and marker in statement:
            prefix, ranked = statement.split(marker, 1)
            ranked = ranked.replace("WHERE owner_reply.status", "WHERE guard_wait() AND owner_reply.status", 1)
            statement = prefix + marker + ranked
            injected = True
        return statement, parameters

    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(text(f"""CREATE FUNCTION guard_wait() RETURNS boolean
                LANGUAGE plpgsql VOLATILE AS $$ BEGIN
                PERFORM pg_advisory_xact_lock({key}); RETURN TRUE; END; $$"""))
        async with sessions() as session, session.begin():
            session.add(OwnerControlState(actor_id=333, revision=1, storage={}))
            session.add(OwnerAction(update_id=333, actor_id=333))
            await session.flush()
            session.add(OwnerReply(update_id=333, actor_id=333, revision=1, status="pending",
                payload={"chat_id":333,"anchor":None,"text":"Saved","markup":{"inline_keyboard":[]},
                         "storage_key":"ui"}))
        bot = AsyncMock()
        bot.send_message.return_value = SimpleNamespace(message_id=44)
        event.listen(engine.sync_engine, "before_cursor_execute", gate, retval=True)
        async with sessions() as blocker, blocker.begin():
            await blocker.execute(text(f"SELECT pg_advisory_xact_lock({key})"))
            stale = asyncio.create_task(owner_reply.deliver_next_reply(bot))
            async with asyncio.timeout(2):
                while not await blocker.scalar(text(f"""SELECT count(*) FROM pg_locks
                    WHERE locktype='advisory' AND objid={key} AND NOT granted""")):
                    await asyncio.sleep(0.01)
            async with sessions() as winner, winner.begin():
                await winner.execute(update(OwnerReply).where(OwnerReply.update_id == 333).values(
                    status=terminal, attempts=1, delivered_at=datetime.now(UTC),
                    available_at=datetime.now(UTC) + timedelta(minutes=1),
                    lease_expires_at=datetime.now(UTC) + timedelta(minutes=1) if terminal == "sending" else None))
        assert await asyncio.wait_for(stale, 2) is False
        bot.send_message.assert_not_awaited()
        bot.edit_message_text.assert_not_awaited()
        async with sessions() as session:
            reply = await session.scalar(select(OwnerReply))
            assert reply and reply.status == terminal and reply.attempts == 1
    finally:
        if injected:
            event.remove(engine.sync_engine, "before_cursor_execute", gate)
        if stale and not stale.done():
            stale.cancel()
            await asyncio.gather(stale, return_exceptions=True)
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
