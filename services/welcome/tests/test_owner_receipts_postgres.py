from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import EditMessageText, SendMessage
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import db, learning, owner_reply
from gramly_welcome.models import Owner, OwnerControlState, OwnerNotification
from gramly_welcome.private_subscriptions import queue_notice
from gramly_welcome.workers import notifications

URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="PostgreSQL required")


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, int, int, Any]]:
    assert URL
    engine = create_async_engine(URL)
    sessions = async_sessionmaker(engine, class_=db.ApplicationSession, expire_on_commit=False)
    actor = -(uuid.uuid4().int % 1_000_000_000_000)
    async with sessions() as session:
        owner = Owner(telegram_id=actor)
        session.add(owner)
        await session.commit()
        owner_id = owner.id
    client = SimpleNamespace(id=777, send_message=AsyncMock(return_value=SimpleNamespace(message_id=900)),
        edit_message_text=AsyncMock(), delete_message=AsyncMock())
    monkeypatch.setattr(notifications, "session_factory", sessions)
    monkeypatch.setattr(notifications, "interface_bot", lambda: client)
    monkeypatch.setattr(owner_reply, "owner_engine", lambda: engine)
    async def claim(session: Any, worker: str, *, lease_seconds: int) -> Any:
        result = await session.scalar(select(OwnerNotification).where(OwnerNotification.owner_id == owner_id,
            OwnerNotification.status.in_(["pending", "retry"])).order_by(OwnerNotification.id))
        if result is None:
            return None
        result.status, result.lease_owner = "processing", worker
        result.attempts += 1
        await session.commit()
        return result, actor
    monkeypatch.setattr(notifications, "claim_notification", claim)
    yield sessions, owner_id, actor, client
    async with sessions() as session, session.begin():
        await session.execute(delete(OwnerControlState).where(OwnerControlState.actor_id == actor))
        await session.execute(delete(Owner).where(Owner.id == owner_id))
    await engine.dispose()


async def notice(sessions: Any, owner: int, event: str, *, temporary: bool = False) -> int:
    async with sessions() as session:
        await queue_notice(session, owner_id=owner, key=f"wallet:{owner}:{event}", title="Баланс USDT", body="Сумма 5.00 USDT",
            ui={"receipt_key": f"wallet:{owner}", "event": event, "temporary": temporary})
        await session.commit()
        return int(await session.scalar(select(OwnerNotification.id).where(OwnerNotification.owner_id == owner,
            OwnerNotification.dedupe_key == f"wallet:{owner}:{event}")))


@pytest.mark.asyncio
async def test_receipt_removes_only_its_invoice_after_successful_send(store: Any) -> None:
    sessions, owner, actor, client = store
    key = f"welcome:owner-ui:777:{actor}:{actor}"
    async with sessions() as session:
        session.add(OwnerControlState(actor_id=actor, revision=4, storage={key: json.dumps({
            "message_id": 45, "operation_key": f"wallet:{owner}", "actions": {"ui:pay": "wallet:pay:1"}})}))
        await session.commit()
    row_id = await notice(sessions, owner, "paid")
    async def delete(*args: Any, **kwargs: Any) -> None:
        async with sessions() as session:
            row = await session.get(OwnerNotification, row_id)
            assert row and row.status == "sent" and row.payload["delivery"]["message_id"] == 900
    client.delete_message.side_effect = delete
    assert await notifications.process_one()
    client.send_message.assert_awaited_once()
    client.delete_message.assert_awaited_once_with(actor, 45, request_timeout=1)
    async with sessions() as session:
        state = await session.get(OwnerControlState, actor)
        assert state and state.revision == 5
        current = json.loads(state.storage[key])
        assert not current.get("message_id") and not current["actions"]
        row = await session.get(OwnerNotification, row_id)
        assert row and not row.payload["delivery"]["cleanup_pending"]


@pytest.mark.asyncio
async def test_late_payment_does_not_delete_other_open_section(store: Any) -> None:
    sessions, owner, actor, client = store
    key = f"welcome:owner-ui:777:{actor}:{actor}"
    async with sessions() as session:
        session.add(OwnerControlState(actor_id=actor, revision=7, storage={key: json.dumps({
            "message_id": 45, "operation_key": None, "route": "menu:bots", "actions": {"ui:a": "bot:1"}})}))
        await session.commit()
    await notice(sessions, owner, "paid")
    assert await notifications.process_one()
    client.delete_message.assert_not_awaited()
    client.edit_message_text.assert_not_awaited()
    async with sessions() as session:
        state = await session.get(OwnerControlState, actor)
        assert state and state.revision == 7 and json.loads(state.storage[key])["message_id"] == 45


@pytest.mark.asyncio
async def test_review_is_replaced_after_one_final_receipt_is_confirmed(store: Any) -> None:
    sessions, owner, actor, client = store
    await notice(sessions, owner, "review", temporary=True)
    assert await notifications.process_one()
    await notice(sessions, owner, "paid")
    client.send_message.return_value = SimpleNamespace(message_id=901)
    assert await notifications.process_one()
    assert client.send_message.await_count == 2
    client.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_first_send_never_replays_or_deletes_invoice(store: Any) -> None:
    sessions, owner, actor, client = store
    client.send_message.side_effect = TelegramNetworkError(method=SendMessage(chat_id=actor, text="x"), message="timeout")
    row_id = await notice(sessions, owner, "paid")
    assert await notifications.process_one()
    assert not await notifications.process_one()
    assert client.send_message.await_count == 1
    client.delete_message.assert_not_awaited()
    async with sessions() as session:
        row = await session.get(OwnerNotification, row_id)
        assert row and row.status == "failed" and row.last_error == "initial_send_outcome_unknown"


@pytest.mark.asyncio
async def test_crash_after_sending_marker_does_not_resend(store: Any) -> None:
    sessions, owner, actor, client = store
    row_id = await notice(sessions, owner, "paid")
    async with sessions() as session:
        row = await session.get(OwnerNotification, row_id)
        assert row
        row.payload = {**row.payload, "delivery": {"phase": "sending", "message_id": None}}
        await session.commit()
    assert await notifications.process_one()
    client.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_receipt_claims_are_serialized(store: Any) -> None:
    sessions, owner, _actor, _client = store
    a = await notice(sessions, owner, "review", temporary=True)
    await notice(sessions, owner, "paid")
    # Old fixed due dates isolate this group from other test owners without changing them.
    async with sessions() as session:
        rows = list((await session.scalars(select(OwnerNotification).where(OwnerNotification.owner_id == owner))).all())
        for row in rows:
            row.due_at = datetime(1970, 1, 1, tzinfo=UTC)
        await session.commit()
    async def claim(worker: str) -> Any:
        async with sessions() as session:
            return await learning.claim_notification(session, worker, now=datetime(1971, 1, 1, tzinfo=UTC))
    results = await asyncio.gather(claim("a"), claim("b"))
    claimed = [x for x in results if x is not None]
    assert len(claimed) == 1 and claimed[0][0].id == a


@pytest.mark.asyncio
async def test_delete_timeout_retries_cleanup_without_resending_receipt(store: Any) -> None:
    sessions, owner, actor, client = store
    key = f"welcome:owner-ui:777:{actor}:{actor}"
    async with sessions() as session:
        session.add(OwnerControlState(actor_id=actor, storage={key: json.dumps({
            "message_id": 45, "operation_key": f"wallet:{owner}"})}))
        await session.commit()
    client.delete_message.side_effect = TimeoutError()
    row_id = await notice(sessions, owner, "paid")
    assert await notifications.process_one()
    async with sessions() as session:
        row = await session.get(OwnerNotification, row_id)
        assert row and row.payload["delivery"]["cleanup_pending"]
    client.delete_message.side_effect = None
    assert await notifications._cleanup(row_id)
    assert client.send_message.await_count == 1
    assert client.delete_message.await_count == 2


@pytest.mark.asyncio
async def test_temporary_review_id_is_removed_from_cleanup_when_it_becomes_final(store: Any) -> None:
    sessions, owner, actor, client = store
    key = f"welcome:owner-ui:777:{actor}:{actor}"
    async with sessions() as session:
        session.add(OwnerControlState(actor_id=actor, storage={key: json.dumps({"message_id": 45})}))
        await session.commit()
    await notice(sessions, owner, "review", temporary=True)
    assert await notifications.process_one()
    async with sessions() as session:
        state = await session.get(OwnerControlState, actor)
        assert state and json.loads(state.storage[key])["retired_preview_ids"] == [900]
    await notice(sessions, owner, "paid")
    client.send_message.return_value = SimpleNamespace(message_id=901)
    assert await notifications.process_one()
    async with sessions() as session:
        state = await session.get(OwnerControlState, actor)
        assert state and json.loads(state.storage[key])["retired_preview_ids"] == []
    assert client.send_message.await_count == 2
    client.delete_message.assert_awaited_once_with(actor, 900, request_timeout=1)


@pytest.mark.asyncio
async def test_deleted_review_gets_one_new_confirmed_receipt(store: Any) -> None:
    sessions, owner, actor, client = store
    await notice(sessions, owner, "review", temporary=True)
    assert await notifications.process_one()
    await notice(sessions, owner, "paid")
    method = EditMessageText(text="paid", chat_id=actor, message_id=900)
    client.edit_message_text.side_effect = TelegramBadRequest(method=method, message="message to edit not found")
    client.send_message.return_value = SimpleNamespace(message_id=901)
    assert await notifications.process_one()
    assert client.send_message.await_count == 2
    client.edit_message_text.assert_not_awaited()
    assert not await notifications.process_one()


@pytest.mark.asyncio
async def test_429_before_send_can_retry_without_duplicate_receipt(store: Any) -> None:
    sessions, owner, actor, client = store
    row_id = await notice(sessions, owner, "paid")
    client.send_message.side_effect = TelegramRetryAfter(method=SendMessage(chat_id=actor, text="paid"),
        message="retry", retry_after=1)
    assert await notifications.process_one()
    async with sessions() as session:
        row = await session.get(OwnerNotification, row_id)
        assert row and row.status == "retry"
    client.send_message.side_effect = None
    assert await notifications.process_one()
    async with sessions() as session:
        row = await session.get(OwnerNotification, row_id)
        assert row and row.status == "sent" and row.payload["delivery"]["message_id"] == 900


@pytest.mark.asyncio
async def test_two_operations_keep_two_distinct_receipts(store: Any) -> None:
    sessions, owner, _actor, client = store
    await notice(sessions, owner, "first-paid")
    assert await notifications.process_one()
    async with sessions() as session:
        await queue_notice(session, owner_id=owner, key=f"other:{owner}", title="Оплачено", body="Другой счёт",
            ui={"receipt_key": f"wallet:other:{owner}", "event": "paid"})
        await session.commit()
    client.send_message.return_value = SimpleNamespace(message_id=901)
    assert await notifications.process_one()
    assert client.send_message.await_count == 2
    client.edit_message_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_cleanup_metadata_scan_is_bounded_and_resumes_without_skipping(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions, owner, _actor, _client = store
    async with sessions() as session:
        rows = [OwnerNotification(owner_id=owner, kind="subscription_change", dedupe_key=f"seek:{owner}:{i}",
            payload={"delivery": {"cleanup_pending": i == 100}}, status="sent", due_at=datetime.now(UTC))
            for i in range(103)]
        session.add_all(rows)
        await session.commit()
        start, target, end = rows[0].id, rows[100].id, rows[-1].id
    monkeypatch.setattr(notifications, "_cleanup_cursor", start - 1)
    assert await notifications._next_cleanup_id() is None
    assert notifications._cleanup_cursor == start + 99
    assert await notifications._next_cleanup_id() == target
    assert notifications._cleanup_cursor == target
    assert await notifications._next_cleanup_id() is None
    assert notifications._cleanup_cursor == 0
    assert end > target


@pytest.mark.asyncio
async def test_navigation_deleting_old_review_cannot_delete_the_new_receipt(store: Any) -> None:
    sessions, owner, actor, client = store
    await notice(sessions, owner, "review", temporary=True)
    assert await notifications.process_one()
    await notice(sessions, owner, "paid")
    async def send_final(*args: Any, **kwargs: Any) -> Any:
        # An already-started navigation cleanup owns the old temporary ID.
        await client.delete_message(actor, 900, request_timeout=1)
        return SimpleNamespace(message_id=901)
    client.send_message.side_effect = send_final
    assert await notifications.process_one()
    assert all(call.args[1] != 901 for call in client.delete_message.await_args_list)
    client.edit_message_text.assert_not_awaited()



@pytest.mark.asyncio
async def test_long_announcement_parts_are_durable_and_each_sent_once(store: Any) -> None:
    sessions, owner, actor, client = store
    async with sessions() as session:
        row = OwnerNotification(owner_id=owner, kind="announcement", dedupe_key="announcement:long",
            due_at=datetime.now(UTC), payload={"title": "Обновление", "body": "x" * 4096})
        session.add(row)
        await session.commit()
        root_id = row.id
    async with sessions() as session:
        claimed = await cast(Any, notifications).claim_notification(session, notifications.WORKER_ID, lease_seconds=60)
    assert claimed
    payload = await notifications._announcement_payload(claimed[0])
    assert payload and payload["pagination"]["parts"] == 2
    # Simulate reclaim after a restart between page creation and the first Telegram call.
    async with sessions() as session:
        row = await session.get(OwnerNotification, root_id)
        assert row
        row.status = "retry"
        await session.commit()
    assert await notifications.process_one()
    client.send_message.return_value = SimpleNamespace(message_id=901)
    assert await notifications.process_one()
    assert not await notifications.process_one()
    assert client.send_message.await_count == 2
    assert "".join(c.args[1].split("\n\n", 1)[1] for c in client.send_message.await_args_list) == "x" * 4096
    async with sessions() as session:
        rows = (await session.scalars(select(OwnerNotification).where(OwnerNotification.owner_id == owner).order_by(OwnerNotification.id))).all()
        assert len(rows) == 2 and all(r.status == "sent" for r in rows)
        assert [r.sequence for r in rows] == [0, 1]
        assert [r.payload["delivery"]["message_id"] for r in rows] == [900, 901]
