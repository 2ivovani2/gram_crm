from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from time import monotonic
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import bot_transfer, broadcasts, maintenance, media_cleanup, media_quota
from gramly_welcome.config import get_settings
from gramly_welcome.content_service import ContentValidationError
from gramly_welcome.models import (
    Base,
    Broadcast,
    BroadcastRecipient,
    Channel,
    Contact,
    ContentAttachment,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    DeliveryOperation,
    EditorMedia,
    FlowDelivery,
    ManagedBot,
    Owner,
)
from gramly_welcome.storage import ObjectStorage

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="PostgreSQL required")


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[async_sessionmaker[Any]]:
    assert DATABASE_URL
    schema = "media_security_" + uuid.uuid4().hex
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(media_quota, "independent_session", sessions)
    monkeypatch.setattr(media_cleanup, "independent_session", sessions)
    monkeypatch.setattr(media_quota, "access_for_owner", AsyncMock(return_value=SimpleNamespace(media_storage_bytes=100)))
    monkeypatch.setattr("gramly_welcome.commercial.access_for_owner", AsyncMock(return_value=SimpleNamespace(entitled=True, max_bots=10, media_storage_bytes=1000)))
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add_all([Owner(id=1, telegram_id=1), Owner(id=2, telegram_id=2)])
            await session.flush()
            session.add(ManagedBot(id=1, owner_id=1, public_id=uuid.uuid4(), telegram_id=1,
                                   display_name="test", token_ciphertext="test", webhook_secret="test", path_secret="test"))
            await session.flush()
            session.add(Channel(connection_enabled=True, is_active=True, id=1, bot_id=1, telegram_id=1, title="test"))
            session.add(Contact(id=1, bot_id=1, telegram_id=1, bot_started=True, consent_status="active"))
        yield sessions
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


def descriptor(key: str, size: int = 10) -> dict[str, Any]:
    return {"media_type": "document", "storage_key": key, "size": size,
            "original_name": "file.pdf", "mime_type": "application/pdf", "payload": {}}


def content(*attachments: dict[str, Any]) -> dict[str, Any]:
    return {"payload": {"type": "text", "text": "Hello"}, "attachments": list(attachments)}


async def test_forged_descriptors_rejected_and_owned_metadata_canonical(store: async_sessionmaker[Any]) -> None:
    owned, victim = uuid.uuid4(), uuid.uuid4()
    async with store() as session, session.begin():
        session.add_all([EditorMedia(id=owned, owner_id=1, descriptor=descriptor("editor/1/own")),
                         EditorMedia(id=victim, owner_id=2, descriptor=descriptor("editor/2/private"))])
    for malicious in (
        descriptor("editor/2/private"),
        {**descriptor("editor/2/private"), "media_id": str(owned)},
        {"media_id": str(victim)}, {"media_id": "invalid"},
    ):
        async with store() as session:
            with pytest.raises(ContentValidationError):
                await broadcasts.verify_broadcast_media(session, 1, content(malicious))
    async with store() as session:
        resolved = await broadcasts.verify_broadcast_media(session, 1, content({
            "media_id": str(owned), "size": 999999, "mime_type": "text/html",
            "payload": {"caption": "My caption", "url": "https://evil.invalid"},
        }))
        assert resolved["attachments"][0] == {**descriptor("editor/1/own"), "media_id": str(owned),
                                               "payload": {"caption": "My caption"}}
        legacy = await broadcasts.verify_broadcast_media(session, 1, content(descriptor("editor/1/own")), allow_legacy=True)
        assert legacy["attachments"][0]["media_id"] == str(owned)
        with pytest.raises(ContentValidationError):
            await broadcasts.verify_broadcast_media(session, 1, content(descriptor("editor/2/private")), allow_legacy=True)


async def test_persisted_broadcast_revalidated_at_launch_and_worker(store: async_sessionmaker[Any]) -> None:
    async with store() as session, session.begin():
        session.add(Broadcast(id=1, owner_id=1, bot_id=1, name="old", idempotency_key="old",
                              content=content(descriptor("editor/2/private"))))
        await session.flush()
        session.add(BroadcastRecipient(id=1, broadcast_id=1, contact_id=1, due_at=datetime.now(UTC)))
    async with store() as session:
        with pytest.raises(ContentValidationError):
            await broadcasts.launch_broadcast(session, owner_id=1, broadcast_id=1, scheduled_at=None)
    async with store() as session:
        with pytest.raises(ContentValidationError):
            await broadcasts.load_broadcast_context(session, 1)


async def test_transfer_copies_file_authority_and_preserves_source_owner(store: async_sessionmaker[Any]) -> None:
    media_id = uuid.uuid4()
    async with store() as session, session.begin():
        session.add(EditorMedia(id=media_id, owner_id=1, descriptor=descriptor("editor/1/shared")))
        session.add(Broadcast(id=1, owner_id=1, bot_id=1, name="transfer", idempotency_key="transfer",
                              content=content({**descriptor("editor/1/shared"), "media_id": str(media_id)})))
    async with store() as session, session.begin():
        await bot_transfer.transfer_bot(session, bot_id=1, target_owner_id=2, admin_username="test", reason="test")
    async with store() as session:
        row = await session.get(Broadcast, 1)
        assert row is not None and row.owner_id == 2
        copied_id = uuid.UUID(row.content["attachments"][0]["media_id"])
        assert copied_id != media_id
        clone = await session.get(EditorMedia, copied_id)
        original = await session.get(EditorMedia, media_id)
        assert clone is not None and clone.owner_id == 2
        assert original is not None and original.owner_id == 1
        await broadcasts.verify_broadcast_media(session, 2, row.content)


async def test_parallel_uploads_cannot_exceed_quota_and_failed_reservation_releases(store: async_sessionmaker[Any]) -> None:
    outcomes = await asyncio.gather(*(media_quota.reserve_upload(1, 60) for _ in range(4)), return_exceptions=True)
    accepted = [item for item in outcomes if isinstance(item, uuid.UUID)]
    assert len(accepted) == 1
    assert all(isinstance(item, uuid.UUID) or isinstance(item, HTTPException) and item.status_code == 413 for item in outcomes)
    await media_quota.release_upload(accepted[0])
    next_id = await media_quota.reserve_upload(1, 60)
    await media_quota.finish_upload(next_id, descriptor("editor/1/complete", size=60))
    with pytest.raises(HTTPException) as error:
        await media_quota.reserve_upload(1, 41)
    assert error.value.status_code == 413
    async with store() as session:
        assert await session.scalar(select(func.count()).select_from(EditorMedia)) == 1


async def test_parallel_upload_count_is_shared_across_replicas(store: async_sessionmaker[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(media_quota, "access_for_owner", AsyncMock(return_value=SimpleNamespace(media_storage_bytes=1000)))
    outcomes = await asyncio.gather(*(media_quota.reserve_upload(1, 60) for _ in range(4)), return_exceptions=True)
    assert sum(isinstance(item, uuid.UUID) for item in outcomes) == 2
    assert sum(isinstance(item, HTTPException) and item.status_code == 429 for item in outcomes) == 2


async def test_owner_action_row_lock_does_not_block_quota(store: async_sessionmaker[Any]) -> None:
    async with store() as action, action.begin():
        await action.execute(select(Owner).where(Owner.id == 1).with_for_update(key_share=True))
        media_id = await asyncio.wait_for(media_quota.reserve_upload(1, 10), timeout=1)
        await media_quota.release_upload(media_id)


async def test_actual_size_cannot_exceed_reservation_before_upload(store: async_sessionmaker[Any]) -> None:
    media_id = await media_quota.reserve_upload(1, 1)
    with pytest.raises(HTTPException) as error:
        await media_quota.stage_upload(media_id, descriptor("too-large", size=100))
    assert error.value.status_code == 413
    await media_quota.release_upload(media_id)
    async with store() as session:
        assert await session.get(EditorMedia, media_id) is None


async def test_cleanup_rotates_past_protected_assets_and_deletion_preserves_shared_keys(store: async_sessionmaker[Any]) -> None:
    old = datetime.now(UTC) - timedelta(days=2)
    async with store() as session, session.begin():
        for index in range(20):
            key = f"protected-{index}"
            session.add(EditorMedia(owner_id=1, descriptor=descriptor(key), created_at=old))
            session.add(Broadcast(owner_id=1, bot_id=1, name=key, idempotency_key=key,
                                  content=content(descriptor(key))))
        session.add(EditorMedia(owner_id=1, descriptor=descriptor("later-orphan"), created_at=old + timedelta(hours=1)))
        session.add(EditorMedia(owner_id=2, descriptor=descriptor("shared"), created_at=datetime.now(UTC)))
    deleted = AsyncMock()
    storage = cast(ObjectStorage, SimpleNamespace(delete_many=deleted))
    assert await media_cleanup.cleanup_media(storage) == 0
    await media_cleanup.cleanup_media(storage)
    assert ["later-orphan"] in [call.args[0] for call in deleted.await_args_list]
    # Eager deletion must preserve keys with surviving owner authority.
    async with store() as session, session.begin():
        session.add(EditorMedia(owner_id=2, descriptor=descriptor("transferred")))
    assert await media_cleanup.unreferenced_keys(["transferred", "protected-0", "untracked"]) == ["untracked"]


async def test_concurrent_cleanup_of_duplicate_authorities_does_not_leak_object(store: async_sessionmaker[Any]) -> None:
    old = datetime.now(UTC) - timedelta(days=2)
    async with store() as session, session.begin():
        session.add_all([EditorMedia(owner_id=1, descriptor=descriptor("duplicate"), created_at=old),
                         EditorMedia(owner_id=2, descriptor=descriptor("duplicate"), created_at=old)])
    deleted = AsyncMock()
    storage = cast(ObjectStorage, SimpleNamespace(delete_many=deleted))
    await asyncio.gather(media_cleanup.cleanup_media(storage), media_cleanup.cleanup_media(storage))
    # A later pass completes a skipped locked row if both runs chose one record.
    await media_cleanup.cleanup_media(storage)
    assert any(call.args[0] == ["duplicate"] for call in deleted.await_args_list)
    async with store() as session:
        assert await session.scalar(select(func.count()).select_from(EditorMedia)) == 0


async def test_cleanup_preserves_draft_published_broadcast_and_delivery_snapshots(store: async_sessionmaker[Any]) -> None:
    old = datetime.now(UTC) - timedelta(days=2)
    keys = ["draft", "published", "broadcast", "scheduled", "orphan", "fresh"]
    async with store() as session, session.begin():
        for key in keys:
            session.add(EditorMedia(owner_id=1, descriptor=descriptor(key),
                                    created_at=old if key != "fresh" else datetime.now(UTC)))
        session.add(ContentFlow(id=1, bot_id=1, name="test", kind="welcome"))
        await session.flush()
        session.add_all([ContentFlowVersion(id=1, flow_id=1, version=1, status="draft", author_telegram_id=1),
                         ContentFlowVersion(id=2, flow_id=1, version=2, status="published", author_telegram_id=1)])
        await session.flush()
        session.add_all([ContentStep(id=1, version_id=1, position=0), ContentStep(id=2, version_id=2, position=0)])
        session.add(FlowDelivery(id=1, bot_id=1, contact_id=1, channel_id=1, version_id=2, event_key="test"))
        await session.flush()
        session.add_all([ContentAttachment(step_id=1, position=0, **descriptor("draft")),
                         ContentAttachment(step_id=2, position=0, **descriptor("published"))])
        session.add(Broadcast(id=1, owner_id=1, bot_id=1, name="test", idempotency_key="test", content=content(descriptor("broadcast"))))
        session.add(DeliveryOperation(id=1, flow_delivery_id=1, step_id=2, position=0, operation_type="document",
                                      status="scheduled", due_at=datetime.now(UTC), media=[descriptor("scheduled")]))
    deleted = AsyncMock()
    storage = cast(ObjectStorage, SimpleNamespace(delete_many=deleted))
    assert await media_cleanup.cleanup_media(storage) == 1
    deleted.assert_awaited_once_with(["orphan"])
    async with store() as session:
        assert set(await session.scalars(select(EditorMedia.descriptor["storage_key"].astext))) == set(keys) - {"orphan"}


@pytest.mark.parametrize("run_seconds", [45, 4])
async def test_native_maintenance_media_uses_remaining_run_budget_instead_of_one_asset_budget(
    store: async_sessionmaker[Any], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, run_seconds: int,
) -> None:
    async with store() as session, session.begin():
        for key in ("orphan-first", "orphan-second"):
            session.add(EditorMedia(owner_id=1, descriptor=descriptor(key),
                                    created_at=datetime.now(UTC) - timedelta(days=2)))
    completed: list[list[str]] = []

    async def slow_storage(keys: list[str]) -> None:
        # Each phase is valid, but both together exceed the old 2.5-second batch cap.
        await asyncio.sleep(1.35)
        completed.append(keys)

    storage = cast(ObjectStorage, SimpleNamespace(delete_many=slow_storage))
    settings = get_settings().model_copy(update={"contact_registry_hmac_key": ""})
    monkeypatch.setattr(maintenance, "get_settings", lambda: settings)
    monkeypatch.setattr(maintenance, "independent_session", store)
    monkeypatch.setattr(maintenance, "ObjectStorage", lambda _: storage)
    monkeypatch.setattr(maintenance, "daily_statements", lambda _: {})
    monkeypatch.setattr(maintenance, "ensure_weekly_snapshot", AsyncMock())
    monkeypatch.setattr(maintenance, "RUN_SECONDS", run_seconds)
    started = monotonic()
    await maintenance.maintain()
    elapsed = monotonic() - started
    async with store() as session:
        assets = list(await session.scalars(select(EditorMedia)))
    if run_seconds == 45:
        assert len(completed) == 2 and not assets
        assert elapsed > 2.5
        assert not any("Maintenance unit failed name=media" in record.message for record in caplog.records)
    else:
        # Three seconds stay reserved for the final checkpoint; the remaining
        # batch budget must win over the longer individual storage-phase cap.
        assert not completed and len(assets) == 2
        assert sum(asset.upload_status == "deleting" for asset in assets) == 1
        assert elapsed < run_seconds - 1
        assert any("Maintenance unit failed name=media class=TimeoutError" in record.message
                   for record in caplog.records)


async def test_stuck_media_storage_phase_times_out_with_committed_marker_and_no_database_lock(
    store: async_sessionmaker[Any],
) -> None:
    async with store() as session, session.begin():
        asset = EditorMedia(owner_id=1, descriptor=descriptor("stuck-orphan"),
                            created_at=datetime.now(UTC) - timedelta(days=2))
        session.add(asset)
        await session.flush()
        media_id = asset.id
    entered = asyncio.Event()

    async def stuck_storage(_: list[str]) -> None:
        entered.set()
        await asyncio.Event().wait()

    storage = cast(ObjectStorage, SimpleNamespace(delete_many=stuck_storage))
    task = asyncio.create_task(media_cleanup.cleanup_media(storage))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        # Storage I/O begins after the marking transaction commits. Another
        # writer can immediately lock the same row, even while I/O is stuck.
        async with asyncio.timeout(1), store() as session, session.begin():
            row = await session.scalar(select(EditorMedia).where(EditorMedia.id == media_id)
                                       .with_for_update(nowait=True))
            assert row is not None and row.upload_status == "deleting"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=3.2)
        assert task.done(), "The storage phase must time out itself before the test watchdog"
        async with store() as session:
            row = await session.get(EditorMedia, media_id)
            assert row is not None and row.upload_status == "deleting"
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
