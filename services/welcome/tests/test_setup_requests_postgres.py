from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

import pytest
from sqlalchemy import func, select
from test_scenarios_postgres import URL
from test_scenarios_postgres import store as scenario_store

from gramly_welcome import setup_requests as service
from gramly_welcome.content_service import (
    ContentSetupLocked,
    DraftConflictError,
    lock_content_bot,
    publish_draft,
)
from gramly_welcome.editor_api import EditorStep, SaveDraft, editor_document, save_editor_document
from gramly_welcome.models import (
    ContentFlow,
    ContentFlowVersion,
    ContentSetupRequest,
    ContentStep,
    EditorMedia,
)
from gramly_welcome.setup_access import (
    assert_setup_media_allowed,
    content_setup_scope,
    guard_legacy_content,
    setup_scope,
)
from gramly_welcome.setup_api import unit

store = scenario_store

pytestmark = pytest.mark.skipif(not URL, reason="PostgreSQL required")


async def create(store: Any, *, username: str = "delegate_test") -> tuple[int, str]:
    async with store.sessions() as session, unit(session):
        item, token = await service.create_request(
            session, store.owner, [store.bot.id], username, "Please configure"
        )
        return item.id, token


async def start(store: Any, request_id: int, token: str) -> None:
    async with store.sessions() as session, unit(session):
        item = await service.claim_invite(session, token, store.other, "delegate_test")
        assert item.id == request_id
        await service.action(session, item, store.other, "take", item.status_revision)
        await service.action(session, item, store.other, "start", item.status_revision)


async def save_first(store: Any, request_id: int, text: str = "Prepared by delegate") -> int:
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.other, lock=True)
        row = (await service.mappings(session, item))[0]
        assert row.editor_flow_id is not None
        marker = content_setup_scope.set(
            await setup_scope(
                session,
                item,
                actor_owner_id=store.other.id,
                actor_telegram_id=store.other.telegram_id,
                role="edit",
            )
        )
        try:
            doc = await editor_document(row.editor_flow_id, store.owner.id, store.other.telegram_id, session)
            await save_editor_document(
                doc["version"]["id"],
                SaveDraft(
                    expected_revision=doc["version"]["edit_revision"],
                    first_delay_seconds=0,
                    steps=[EditorStep(payload={"type": "text", "text": text})],
                ),
                owner_id=store.owner.id,
                actor_owner_id=store.other.id,
                actor_telegram_id=store.other.telegram_id,
                session=session,
                idempotency_key=f"setup-test-{request_id}-{doc['version']['edit_revision']}",
            )
            item.package_revision += 1
            row.removed = False
            return row.editor_flow_id
        finally:
            content_setup_scope.reset(marker)


async def submitted(store: Any, request_id: int) -> dict[str, Any]:
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.other, lock=True)
        await service.action(session, item, store.other, "submit", item.status_revision)
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.owner, lock=True)
        data = await service.review(session, item, store.owner, item.status_revision)
        return data


@pytest.mark.asyncio
async def test_invitation_is_single_use_pins_id_and_reissue_revokes_old_link(store: Any) -> None:
    request_id, first = await create(store)
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.owner, lock=True)
        second = await service.action(session, item, store.owner, "reissue", item.status_revision)
        assert second and second != first and item.invite_hash != second
    async with store.sessions() as session:
        with pytest.raises(ValueError):
            await service.claim_invite(session, first, store.other, "delegate_test")
        await session.rollback()
        with pytest.raises(PermissionError):
            await service.claim_invite(session, second, store.other, "wrong_name")
        await session.rollback()
    await start(store, request_id, second)
    async with store.sessions() as session:
        with pytest.raises(ValueError):
            await service.claim_invite(session, second, store.other, "delegate_test")
        await session.rollback()
        item = await service.authorized(session, request_id, store.other)
        assert item.delegate_telegram_id == store.other.telegram_id and item.invite_hash is None
        with pytest.raises(LookupError):
            await service.authorized(
                session, request_id, store.owner.__class__(id=-99, telegram_id=store.other.telegram_id)
            )


@pytest.mark.asyncio
async def test_expired_invite_and_one_open_request(store: Any) -> None:
    request_id, token = await create(store)
    async with store.sessions() as session:
        with pytest.raises(DraftConflictError):
            await service.create_request(session, store.owner, [store.bot.id], "other_user")
        await session.rollback()
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.owner, lock=True)
        item.invite_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    async with store.sessions() as session:
        with pytest.raises(ValueError):
            await service.claim_invite(session, token, store.other, "delegate_test")


@pytest.mark.asyncio
async def test_owner_legacy_and_shared_writers_locked_delegate_scope_has_no_publish_or_other_media(
    store: Any,
) -> None:
    request_id, token = await create(store)
    await start(store, request_id, token)
    async with store.sessions() as session:
        with pytest.raises(ContentSetupLocked):
            await lock_content_bot(session, store.owner.id, bot_id=store.bot.id)
        await session.rollback()
        with pytest.raises(ContentSetupLocked):
            await guard_legacy_content(session, store.bot.id, owner_id=store.owner.id)
        await session.rollback()
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.other, lock=True)
        row = (await service.mappings(session, item))[0]
        assert row.editor_flow_id is not None
        marker = content_setup_scope.set(
            await setup_scope(
                session,
                item,
                actor_owner_id=store.other.id,
                actor_telegram_id=store.other.telegram_id,
                role="edit",
            )
        )
        try:
            doc = await editor_document(row.editor_flow_id, store.owner.id, store.other.telegram_id, session)
            with pytest.raises(ContentSetupLocked):
                await publish_draft(session, store.owner.id, doc["version"]["id"])
            with pytest.raises(ContentSetupLocked):
                await assert_setup_media_allowed(session, EditorMedia(id=__import__("uuid").uuid4()))
        finally:
            content_setup_scope.reset(marker)
    flow_id = await save_first(store, request_id)
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.owner, lock=True)
        await service.action(session, item, store.owner, "cancel", item.status_revision)
    async with store.sessions() as session:
        with pytest.raises(ContentSetupLocked):
            await lock_content_bot(session, store.owner.id, flow_id=flow_id)
        await session.rollback()
        await lock_content_bot(session, store.owner.id, bot_id=store.bot.id)


@pytest.mark.asyncio
async def test_publish_keeps_owner_draft_and_requires_review_of_current_live_version(store: Any) -> None:
    from gramly_welcome.content_service import ensure_default_welcome_flow, open_draft

    async with store.sessions() as session:
        flow = await ensure_default_welcome_flow(session, store.bot.id, store.owner.id)
        draft = await open_draft(session, store.owner.id, flow.id, store.owner.telegram_id)
        session.add(
            ContentStep(version_id=draft.id, position=0, payload={"type": "text", "text": "Original"})
        )
        await publish_draft(session, store.owner.id, draft.id)
        private_draft = await open_draft(session, store.owner.id, flow.id, store.owner.telegram_id)
        own_step = await session.scalar(select(ContentStep).where(ContentStep.version_id == private_draft.id))
        own_step.payload = {"type": "text", "text": "Owner private draft"}
        await session.commit()
        own_id, flow_id = private_draft.id, flow.id
    request_id, token = await create(store)
    await start(store, request_id, token)
    await save_first(store, request_id)
    data = await submitted(store, request_id)
    assert data["flows"][0]["before"]["steps"][0]["payload"]["text"] == "Original"
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.owner, lock=True)
        with pytest.raises(DraftConflictError):
            await service.accept_package(
                session,
                item,
                store.owner,
                item.status_revision,
                data["package_hash"],
                checked_live_hash="changed",
            )
        await service.accept_package(
            session,
            item,
            store.owner,
            item.status_revision,
            data["package_hash"],
            checked_live_hash=data["live_hash"],
        )
    async with store.sessions() as session:
        item = await service.authorized(session, request_id, store.owner)
        assert item.status == "published"
        own = await session.get(ContentFlowVersion, own_id)
        assert own.status == "draft" and own.publish_conflict
        assert (await session.scalar(select(ContentStep).where(ContentStep.version_id == own_id))).payload[
            "text"
        ] == "Owner private draft"
        published = await service.snapshot(session, flow_id)
        assert published["steps"][0]["payload"]["text"] == "Prepared by delegate"
        with pytest.raises(DraftConflictError):
            await publish_draft(session, store.owner.id, own_id)


@pytest.mark.asyncio
async def test_failed_second_bot_rolls_back_entire_publication(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uuid

    from gramly_welcome.models import ManagedBot

    async with store.sessions() as session, unit(session):
        second = ManagedBot(
            owner_id=store.owner.id,
            public_id=uuid.uuid4(),
            telegram_id=store.bot.telegram_id - 10000000000,
            token_ciphertext="test",
            webhook_secret="test",
            path_secret="test",
            display_name="Second",
        )
        session.add(second)
        await session.flush()
        item, token = await service.create_request(
            session, store.owner, [store.bot.id, second.id], "delegate_test"
        )
        request_id = item.id
    await start(store, request_id, token)
    await save_first(store, request_id)
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.other, lock=True)
        rows = await service.mappings(session, item)
        row = next(
            row for row in rows if row.kind == "welcome" and row.editor_flow_id != rows[0].editor_flow_id
        )
        version = await session.scalar(
            select(ContentFlowVersion).where(ContentFlowVersion.flow_id == row.editor_flow_id)
        )
        step = await session.scalar(select(ContentStep).where(ContentStep.version_id == version.id))
        step.payload, row.removed = {"type": "text", "text": "Second prepared"}, False
    data = await submitted(store, request_id)
    original = publish_draft
    calls = 0

    async def fail_second(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("Injected failure")
        return await original(*args, **kwargs)

    monkeypatch.setattr(service, "publish_draft", fail_second)
    with pytest.raises(RuntimeError, match="Injected"):
        async with store.sessions() as session, unit(session):
            item = await service.authorized(session, request_id, store.owner, lock=True)
            await service.accept_package(
                session,
                item,
                store.owner,
                item.status_revision,
                data["package_hash"],
                checked_live_hash=data["live_hash"],
            )
    async with store.sessions() as session:
        item = await service.authorized(session, request_id, store.owner)
        assert item.status == "awaiting_owner" and calls == 2
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ContentFlowVersion)
                .join(ContentFlow)
                .where(
                    ContentFlow.bot_id.in_([store.bot.id, second.id]),
                    ContentFlowVersion.status == "published",
                )
            )
            == 0
        )


@pytest.mark.asyncio
async def test_two_simultaneous_creates_serialize_on_owner(store: Any) -> None:
    import asyncio

    async def attempt() -> Any:
        try:
            return await create(store)
        except DraftConflictError as exc:
            return exc

    results = await asyncio.gather(attempt(), attempt())
    assert sum(isinstance(result, tuple) for result in results) == 1
    assert sum(isinstance(result, DraftConflictError) for result in results) == 1


@pytest.mark.asyncio
async def test_stale_scope_cannot_replay_editor_save_after_revocation(store: Any) -> None:
    from fastapi import HTTPException

    request_id, token = await create(store)
    await start(store, request_id, token)
    await save_first(store, request_id)
    async with store.sessions() as session:
        item = await service.authorized(session, request_id, store.other)
        row = (await service.mappings(session, item))[0]
        scope = await setup_scope(
            session,
            item,
            actor_owner_id=store.other.id,
            actor_telegram_id=store.other.telegram_id,
            role="edit",
        )
        version = await session.scalar(
            select(ContentFlowVersion).where(ContentFlowVersion.flow_id == row.editor_flow_id)
        )
        version_id = version.id
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.owner, lock=True)
        await service.action(session, item, store.owner, "cancel", item.status_revision)
    async with store.sessions() as session:
        assert row.editor_flow_id is not None
        marker = content_setup_scope.set(scope)
        try:
            with pytest.raises((ContentSetupLocked, HTTPException)):
                await save_editor_document(
                    version_id,
                    SaveDraft(
                        expected_revision=1,
                        first_delay_seconds=0,
                        steps=[EditorStep(payload={"type": "text", "text": "Prepared by delegate"})],
                    ),
                    owner_id=store.owner.id,
                    actor_owner_id=store.other.id,
                    actor_telegram_id=store.other.telegram_id,
                    session=session,
                    idempotency_key=f"setup-test-{request_id}-1",
                )
        finally:
            content_setup_scope.reset(marker)


@pytest.mark.asyncio
async def test_http_actions_double_accept_idempotent_and_wrong_actor_denied(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from fastapi import HTTPException

    from gramly_welcome import setup_api

    monkeypatch.setattr(setup_api, "enabled", lambda: None)
    request_id, token = await create(store)
    await start(store, request_id, token)
    await save_first(store, request_id)
    data = await submitted(store, request_id)
    owner: Any = SimpleNamespace(auth=SimpleNamespace(owner=store.owner))
    delegate: Any = SimpleNamespace(auth=SimpleNamespace(owner=store.other))
    async with store.sessions() as session:
        item = await service.authorized(session, request_id, store.owner)
        payload = setup_api.Decision(expected_revision=item.status_revision, review_hash=data["package_hash"])
    async with store.sessions() as session:
        with pytest.raises(HTTPException) as exc:
            await setup_api.decide(request_id, "accept", payload, delegate, session, "accept-package")
        assert exc.value.status_code == 403
    async with store.sessions() as session:
        first = await setup_api.decide(request_id, "accept", payload, owner, session, "accept-package")
    async with store.sessions() as session:
        second = await setup_api.decide(request_id, "accept", payload, owner, session, "accept-package")
        assert first == second and first["status"] == "published"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ContentFlowVersion)
                .join(ContentFlow)
                .where(ContentFlow.bot_id == store.bot.id, ContentFlowVersion.status == "published")
            )
            == 1
        )


@pytest.mark.asyncio
async def test_request_media_30_days_compact_audit_90_and_published_media_protected(store: Any) -> None:
    from unittest.mock import AsyncMock

    from gramly_welcome.media_cleanup import cleanup_media
    from gramly_welcome.models import ContentSetupMedia

    request_id, token = await create(store)
    await start(store, request_id, token)
    await save_first(store, request_id)
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.owner, lock=True)
        descriptor = {
            "storage_key": f"test/setup/{request_id}",
            "media_type": "photo",
            "size": 12,
            "mime_type": "image/jpeg",
            "original_name": "test.jpg",
            "payload": {},
        }
        await service.preserve_media(session, item.id, descriptor)
        asset = await session.scalar(
            select(EditorMedia).where(
                EditorMedia.descriptor["storage_key"].astext == descriptor["storage_key"]
            )
        )
        asset.created_at = datetime.now(UTC) - timedelta(days=2)
        await service.action(session, item, store.owner, "cancel", item.status_revision)
        item.closed_at = datetime.now(UTC) - timedelta(days=29)
    storage = AsyncMock()
    async with store.sessions() as session, unit(session):
        assert await service.prune_setup_requests(session, datetime.now(UTC)) == 0
    assert await cleanup_media(storage, session_maker=store.sessions) == 0
    storage.delete_many.assert_not_called()
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.owner, lock=True)
        item.closed_at = datetime.now(UTC) - timedelta(days=31)
        assert await service.prune_setup_requests(session, datetime.now(UTC)) == 1
        assert item.payload_purged_at and item.note == ""
        assert (
            await session.scalar(select(ContentSetupMedia.id).where(ContentSetupMedia.request_id == item.id))
            is None
        )
    assert await cleanup_media(storage, session_maker=store.sessions) == 1
    storage.delete_many.assert_awaited_once_with([descriptor["storage_key"]])
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.owner, lock=True)
        item.closed_at = datetime.now(UTC) - timedelta(days=91)
        assert await service.prune_setup_requests(session, datetime.now(UTC)) == 1
    async with store.sessions() as session:
        assert await session.get(ContentSetupRequest, request_id) is None


@pytest.mark.asyncio
async def test_closed_comparison_does_not_disclose_later_owner_content(store: Any) -> None:
    request_id, token = await create(store)
    await start(store, request_id, token)
    await save_first(store, request_id)
    data = await submitted(store, request_id)
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.owner, lock=True)
        await service.accept_package(
            session,
            item,
            store.owner,
            item.status_revision,
            data["package_hash"],
            checked_live_hash=data["live_hash"],
        )
        row = (await service.mappings(session, item))[0]
        version = await session.scalar(
            select(ContentFlowVersion).where(
                ContentFlowVersion.flow_id == row.target_flow_id, ContentFlowVersion.status == "published"
            )
        )
        step = await session.scalar(select(ContentStep).where(ContentStep.version_id == version.id))
        step.payload = {"type": "text", "text": "Private update after access closed"}
    async with store.sessions() as session:
        item = await service.authorized(session, request_id, store.other)
        comparison = await service.comparison(session, item)
        assert "Private update after access closed" not in str(comparison)
        assert "Prepared by delegate" in str(comparison)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["keep_draft", "use_published"])
async def test_owner_resolves_conflict_against_exact_published_version(
    store: Any, choice: Literal["keep_draft", "use_published"]
) -> None:
    from types import SimpleNamespace

    from fastapi import HTTPException

    from gramly_welcome.content_service import ensure_default_welcome_flow, open_draft
    from gramly_welcome.editor_conflicts import ResolveConflict, resolve

    async with store.sessions() as session:
        flow = await ensure_default_welcome_flow(session, store.bot.id, store.owner.id)
        published = await open_draft(session, store.owner.id, flow.id, store.owner.telegram_id)
        session.add(
            ContentStep(version_id=published.id, position=0, payload={"type": "text", "text": "Published"})
        )
        await publish_draft(session, store.owner.id, published.id)
        draft = await open_draft(session, store.owner.id, flow.id, store.owner.telegram_id)
        step = await session.scalar(select(ContentStep).where(ContentStep.version_id == draft.id))
        step.payload = {"type": "text", "text": "Owner private"}
        draft.publish_conflict = True
        await session.commit()
        await session.refresh(draft)
        flow_id, old_id, revision, published_id = flow.id, draft.id, draft.edit_revision, published.id
    user: Any = SimpleNamespace(auth=SimpleNamespace(owner=store.owner))
    async with store.sessions() as session:
        with pytest.raises(HTTPException) as exc:
            await resolve(
                flow_id,
                ResolveConflict(choice=choice, expected_revision=revision, published_id=-1),
                user,
                session,
                "wrong-review",
            )
        assert exc.value.status_code == 409
    async with store.sessions() as session:
        doc = await resolve(
            flow_id,
            ResolveConflict(choice=choice, expected_revision=revision, published_id=published_id),
            user,
            session,
            "resolve-review",
        )
        assert not doc["version"]["publish_conflict"]
        assert doc["steps"][0]["payload"]["text"] == (
            "Owner private" if choice == "keep_draft" else "Published"
        )
        old = await session.get(ContentFlowVersion, old_id)
        assert old.status == ("draft" if choice == "keep_draft" else "archived")


@pytest.mark.asyncio
async def test_legacy_welcome_is_still_published_while_request_is_open(store: Any) -> None:
    from gramly_welcome.models import WelcomeMessageVersion

    async with store.sessions() as session, unit(session):
        session.add(
            WelcomeMessageVersion(
                bot_id=store.bot.id,
                version=1,
                is_active=True,
                author_telegram_id=store.owner.telegram_id,
                payload={"type": "text", "text": "Legacy greeting"},
            )
        )
    request_id, _ = await create(store)
    async with store.sessions() as session:
        item = await service.authorized(session, request_id, store.owner)
        row = (await service.mappings(session, item))[0]
        assert row.base_snapshot["steps"][0]["payload"]["text"] == "Legacy greeting"
        current = await service.snapshot(session, row.target_flow_id)
        assert current["steps"][0]["payload"]["text"] == "Legacy greeting"


@pytest.mark.asyncio
async def test_restricted_document_omits_approval_controls(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from gramly_welcome import setup_api

    monkeypatch.setattr(setup_api, "enabled", lambda: None)
    request_id, token = await create(store)
    await start(store, request_id, token)
    async with store.sessions() as session:
        item = await service.authorized(session, request_id, store.other)
        row = (await service.mappings(session, item))[0]
        assert row.editor_flow_id is not None
        doc = await setup_api.read_editor(
            request_id,
            row.editor_flow_id,
            cast(Any, SimpleNamespace(auth=SimpleNamespace(owner=store.other))),
            session,
        )
        assert "auto_approve" not in doc["version"] and "approval_channels" not in doc["version"]
        assert all(set(channel) == {"id", "title"} for channel in doc["channels"])


@pytest.mark.asyncio
async def test_invite_is_not_persisted_in_idempotency_response(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from gramly_welcome import setup_api
    from gramly_welcome.models import IdempotencyRecord

    monkeypatch.setattr(setup_api, "enabled", lambda: None)
    async with store.sessions() as session:
        result = await setup_api.create(
            setup_api.CreateRequest(bot_ids=[store.bot.id], username="delegate_test"),
            cast(Any, SimpleNamespace(auth=SimpleNamespace(owner=store.owner))),
            session,
            "create-once",
        )
        record = await session.scalar(
            select(IdempotencyRecord).where(
                IdempotencyRecord.owner_id == store.owner.id, IdempotencyRecord.key == "create-once"
            )
        )
        assert result["invite_token"] not in str(record.response_body)
        assert "invite_token" not in record.response_body


@pytest.mark.asyncio
async def test_invite_accepts_fresh_active_collectible_alias(store: Any) -> None:
    request_id, token = await create(store, username="abcd")
    async with store.sessions() as session, unit(session):
        item = await service.claim_invite(session, token, store.other, ["main_username", "ABCD"])
        assert item.id == request_id and item.delegate_telegram_id == store.other.telegram_id


@pytest.mark.asyncio
async def test_http_invite_replay_uses_pinned_role_without_regranting_closed_access(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from gramly_welcome import setup_api

    monkeypatch.setattr(setup_api, "enabled", lambda: None)

    class Client:
        def __init__(self, *args: Any) -> None:
            pass

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def get_chat(self, *args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(username="main_username", active_usernames=["delegate_test"])

    monkeypatch.setattr(setup_api, "Bot", Client)
    request_id, token = await create(store)
    user: Any = SimpleNamespace(auth=SimpleNamespace(owner=store.other))
    settings: Any = SimpleNamespace(interface_bot_token="local-test-only")
    async with store.sessions() as session:
        first = await setup_api.claim(setup_api.Claim(token=token), user, session, settings, "claim-invite")
        assert first["status"] == "sent" and first["invite_claimed"]
    async with store.sessions() as session, unit(session):
        item = await service.authorized(session, request_id, store.owner, lock=True)
        await service.action(session, item, store.owner, "cancel", item.status_revision)
    async with store.sessions() as session:
        replay = await setup_api.claim(setup_api.Claim(token=token), user, session, settings, "claim-invite")
        assert replay["status"] == "cancelled_by_owner" and replay["bots"] == []
