"""Private membership regressions in isolated PostgreSQL schemas; providers mocked."""
from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telethon import functions, types, utils
from telethon.errors import FloodWaitError, InviteHashExpiredError

from gramly_welcome import hello_capacity, view_bot, view_pool, view_private
from gramly_welcome.config import Settings
from gramly_welcome.crypto import TokenKeyring
from gramly_welcome.models import (
    Base,
    Owner,
    ViewChannelSnapshot,
    ViewCollectionRun,
    ViewMtprotoAccount,
    ViewPrivateChannel,
)

CHANNEL = -1001234567890
INVITE = "SyntheticInvite123"


def guarded_database_target(url: str) -> tuple[str, str]:
    parsed = urlsplit(url)
    assert parsed.scheme == "postgresql+asyncpg" and not parsed.query and not parsed.fragment
    assert parsed.hostname in {"localhost", "127.0.0.1", "postgres"}
    assert parsed.port is None or 0 < parsed.port < 65536
    assert parsed.path in {"/gramly_welcome_test", "/gramly_welcome_view_binding_test"}
    assert parsed.username
    return parsed.path[1:], unquote(parsed.username)


@pytest_asyncio.fixture
async def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[Any]:
    url = os.environ.get("WELCOME_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("WELCOME_TEST_DATABASE_URL is not set")
    database, role = guarded_database_target(url)
    schema = "view_binding_" + uuid4().hex
    engine = create_async_engine(url, pool_size=4, max_overflow=0, connect_args={
        "server_settings": {"search_path": schema, "statement_timeout": "2000", "lock_timeout": "1000"}})
    async with engine.begin() as connection:
        assert await connection.scalar(text("SELECT current_database()")) == database
        assert await connection.scalar(text("SELECT current_user")) == role
        await connection.execute(text("CREATE SCHEMA " + schema))
        tables = [Base.metadata.tables[model.__tablename__] for model in (Owner, ViewMtprotoAccount, ViewPrivateChannel, ViewChannelSnapshot, ViewCollectionRun)]
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(database_url=url, token_encryption_keys=json.dumps({"1": Fernet.generate_key().decode()}),
        view_mtproto_api_id=1, view_mtproto_api_hash="synthetic-not-used")
    keys = TokenKeyring.parse(settings.token_encryption_keys)
    now = datetime.now(UTC)
    async with sessions() as session, session.begin():
        session.add_all([Owner(id=owner, telegram_id=owner * 1000) for owner in (7, 8, 9)])
        for identifier in (11, 22, 33, 44, 55):
            session.add(ViewMtprotoAccount(id=identifier, telegram_id=identifier * 1000,
                encrypted_session=str(identifier), status="unavailable" if identifier == 11 else "healthy",
                disabled=identifier == 11, checked_at=now))
        await session.flush()
        session.add(ViewPrivateChannel(id=1, owner_id=7, channel_id=CHANNEL, account_id=11, title="Synthetic",
            invite_ciphertext=keys.encrypt(INVITE), invite_fingerprint=sha256(INVITE.encode()).hexdigest(), status="active"))
    state = SimpleNamespace(leased=[], calls=[], invite="new", flood=False, on_full=None)
    entity = SimpleNamespace(broadcast=True, title="Synthetic", identity=CHANNEL)

    class Client:
        async def is_user_authorized(self) -> bool:
            return True

        async def disconnect(self) -> None:
            return None

        async def get_entity(self, channel_id: int) -> SimpleNamespace:
            assert channel_id == CHANNEL
            if state.flood:
                raise FloodWaitError(request=None, capture=30)
            return entity

        async def __call__(self, request: Any) -> Any:
            state.calls.append(type(request).__name__)
            if isinstance(request, functions.messages.CheckChatInviteRequest):
                assert request.hash == INVITE
                if state.invite == "expired":
                    raise InviteHashExpiredError(request=None)
                return types.ChatInvite(title="Synthetic", color=0, photo=types.PhotoEmpty(id=1), participants_count=12,
                    channel=True, broadcast=True, request_needed=state.invite == "approval")
            if isinstance(request, functions.messages.ImportChatInviteRequest):
                assert request.hash == INVITE
                return SimpleNamespace(updates=SimpleNamespace(chats=[entity]))
            assert isinstance(request, functions.channels.GetFullChannelRequest)
            if state.on_full:
                await state.on_full()
            return SimpleNamespace(full_chat=SimpleNamespace(participants_count=12))

    @asynccontextmanager
    async def client_for_bytes(raw: bytes) -> AsyncIterator[Any]:
        state.leased.append(int(raw.decode()))
        path = tmp_path / (raw.decode() + ".session")
        path.write_bytes(raw)
        yield Client(), path

    monkeypatch.setattr(hello_capacity, "view_capacity_available", AsyncMock(return_value=True))
    for module in (view_pool, view_private, view_bot):
        monkeypatch.setattr(module, "session_factory", sessions)
    for module in (view_pool, view_private):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(view_pool, "_client_for_bytes", client_for_bytes)
    monkeypatch.setattr(view_pool, "open_session", lambda value: value.encode())
    monkeypatch.setattr(view_pool, "seal_session", lambda raw: raw.decode())
    monkeypatch.setattr(view_private, "_link_event", AsyncMock(return_value=False))
    monkeypatch.setattr(view_private, "collect_one", AsyncMock(return_value=True))
    monkeypatch.setattr(utils, "get_peer_id", lambda target: target.identity)
    try:
        yield sessions, state, entity, keys
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("DROP SCHEMA " + schema + " CASCADE"))
        await engine.dispose()


async def binding(sessions: Any, owner: int, account: int, identifier: int) -> None:
    async with sessions() as session, session.begin():
        session.add(ViewPrivateChannel(id=identifier, owner_id=owner, channel_id=CHANNEL, account_id=account,
            invite_ciphertext="other-owner-authority-not-used", invite_fingerprint="f" * 64, title="Synthetic", status="active"))


@pytest.mark.asyncio
async def test_healthy_existing_membership_ignores_lower_disabled_account_without_join(store: Any) -> None:
    sessions, state, _, _ = store
    await binding(sessions, 8, 22, 2)
    assert (await view_private.analyze_saved_private(7, CHANNEL))[:2] == ("Synthetic", 12)
    assert state.leased == [22] and "ImportChatInviteRequest" not in state.calls
    async with sessions() as session:
        assert (await session.get(ViewPrivateChannel, 1)).account_id == 11
        assert (await session.get(ViewPrivateChannel, 2)).account_id == 22


@pytest.mark.asyncio
async def test_disabled_only_request_repairs_only_requesting_owner_from_stored_invite(store: Any) -> None:
    sessions, state, _, _ = store
    await binding(sessions, 8, 11, 2)
    assert (await view_private.analyze_saved_private(7, CHANNEL))[:2] == ("Synthetic", 12)
    assert len(state.leased) == 1 and state.leased[0] != 11
    assert state.calls.count("ImportChatInviteRequest") == 1
    async with sessions() as session:
        assert (await session.get(ViewPrivateChannel, 1)).account_id == state.leased[0]
        assert (await session.get(ViewPrivateChannel, 2)).account_id == 11
        assert (await session.get(ViewMtprotoAccount, 11)).disabled


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["no_invite", "no_owner_acl", "revoked_grant"])
async def test_missing_authority_never_joins_or_grants_another_owner(store: Any, reason: str) -> None:
    sessions, state, _, _ = store
    if reason == "no_owner_acl":
        await binding(sessions, 8, 22, 2)
    async with sessions() as session, session.begin():
        row = await session.get(ViewPrivateChannel, 1)
        if reason == "no_invite":
            row.invite_ciphertext = ""
        elif reason == "revoked_grant":
            row.status = "lost_access"
    with pytest.raises(view_private.PrivateChannelError):
        await view_private.analyze_saved_private(99 if reason == "no_owner_acl" else 7, CHANNEL)
    assert not state.leased and not state.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["wrong_channel", "approval", "expired", "revoked_during_io"])
async def test_repair_denials_never_transfer_private_binding(store: Any, failure: str) -> None:
    sessions, state, entity, _ = store
    if failure == "wrong_channel":
        entity.identity = CHANNEL + 1
    elif failure in {"approval", "expired"}:
        state.invite = failure
    else:
        async def revoke() -> None:
            async with sessions() as session, session.begin():
                (await session.get(ViewPrivateChannel, 1)).status = "lost_access"
        state.on_full = revoke
    with pytest.raises(view_private.PrivateChannelError):
        await view_private.analyze_saved_private(7, CHANNEL)
    async with sessions() as session:
        row = await session.get(ViewPrivateChannel, 1)
        assert row.account_id == 11
        assert row.status == ("lost_access" if failure == "revoked_during_io" else "active")
    if failure in {"approval", "expired"}:
        assert "ImportChatInviteRequest" not in state.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("denial", ["hello", "busy", "flood"])
async def test_operational_denials_preserve_binding_and_never_rejoin(store: Any, monkeypatch: pytest.MonkeyPatch, denial: str) -> None:
    sessions, state, _, _ = store
    await binding(sessions, 8, 22, 2)
    if denial == "hello":
        monkeypatch.setattr(hello_capacity, "view_capacity_available", AsyncMock(return_value=False))
    elif denial == "busy":
        async with sessions() as session, session.begin():
            (await session.get(ViewMtprotoAccount, 22)).lease_until = datetime.now(UTC) + timedelta(minutes=4)
    else:
        state.flood = True
    if denial == "busy":
        with pytest.raises(view_pool.ViewPoolError) as error:
            async with view_pool.lease_account(private_channel_id=CHANNEL):
                pytest.fail("A leased membership must wait")
        assert not isinstance(error.value, view_pool.PrivateBindingUnavailable)
    with pytest.raises(view_private.PrivateChannelError):
        await view_private.analyze_saved_private(7, CHANNEL)
    assert "ImportChatInviteRequest" not in state.calls
    async with sessions() as session:
        assert (await session.get(ViewPrivateChannel, 1)).account_id == 11
        if denial == "flood":
            assert (await session.get(ViewMtprotoAccount, 22)).status == "cooldown"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,age_minutes", [("healthy", 0), ("cooldown", 0), ("cooldown", 20)])
async def test_existing_member_in_active_cooldown_is_busy_not_missing_authority(
    store: Any, monkeypatch: pytest.MonkeyPatch, status: str, age_minutes: int,
) -> None:
    sessions, state, _, _ = store
    await binding(sessions, 8, 22, 2)
    async with sessions() as session, session.begin():
        row = await session.get(ViewMtprotoAccount, 22)
        row.status = status
        row.checked_at = datetime.now(UTC) - timedelta(minutes=age_minutes)
        row.cooldown_until = datetime.now(UTC) + timedelta(hours=1)
    reconnect = AsyncMock()
    monkeypatch.setattr(view_private, "connect_private", reconnect)
    with pytest.raises(view_pool.ViewPoolError) as error:
        async with view_pool.lease_account(private_channel_id=CHANNEL):
            pytest.fail("A cooling membership must wait")
    assert not isinstance(error.value, view_pool.PrivateBindingUnavailable)
    with pytest.raises(view_private.PrivateChannelError):
        await view_private.analyze_saved_private(7, CHANNEL)
    reconnect.assert_not_awaited()
    assert not state.leased and not state.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", [False, True])
async def test_expired_or_disabled_cooldown_does_not_block_authorized_repair(store: Any, disabled: bool) -> None:
    sessions, state, _, _ = store
    await binding(sessions, 8, 22, 2)
    async with sessions() as session, session.begin():
        row = await session.get(ViewMtprotoAccount, 22)
        row.status, row.disabled = "cooldown", disabled
        row.cooldown_until = datetime.now(UTC) + timedelta(minutes=10) if disabled else datetime.now(UTC) - timedelta(minutes=1)
    assert (await view_private.analyze_saved_private(7, CHANNEL))[:2] == ("Synthetic", 12)
    assert state.leased and state.leased[0] not in {11, 22}
    assert state.calls.count("ImportChatInviteRequest") == 1


@pytest.mark.asyncio
async def test_queued_refresh_reselects_live_membership_after_account_becomes_unhealthy(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions, state, _, _ = store
    await binding(sessions, 8, 22, 2)
    await binding(sessions, 9, 33, 3)
    queued = (7000, 7, CHANNEL)
    async with sessions() as session, session.begin():
        (await session.get(ViewMtprotoAccount, 22)).status = "unavailable"
    monkeypatch.setattr(view_bot, "_admit_analysis", AsyncMock(return_value=True))
    monkeypatch.setattr(view_bot, "measured_windows", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(view_bot, "_channel_card", lambda *_args, **_kwargs: "Synthetic")
    monkeypatch.setattr(view_bot, "_report_keyboard", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(view_bot, "_post_views", AsyncMock(return_value=None))
    monkeypatch.setattr(view_bot, "_send", AsyncMock())
    assert await view_bot._analyze_private_impl(*queued)
    assert state.leased == [33] and "ImportChatInviteRequest" not in state.calls


@pytest.mark.asyncio
async def test_healthy_membership_read_never_returns_data_after_owner_grant_revoked_during_io(store: Any) -> None:
    sessions, state, _, _ = store
    await binding(sessions, 8, 22, 2)

    async def revoke() -> None:
        async with sessions() as session, session.begin():
            (await session.get(ViewPrivateChannel, 1)).status = "lost_access"

    state.on_full = revoke
    with pytest.raises(view_private.PrivateChannelError):
        await view_private.analyze_saved_private(7, CHANNEL)
    assert "ImportChatInviteRequest" not in state.calls


@pytest.mark.asyncio
async def test_queued_refresh_below_three_healthy_accounts_does_not_join(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions, state, _, _ = store
    async with sessions() as session, session.begin():
        for identifier in (22, 33):
            (await session.get(ViewMtprotoAccount, identifier)).status = "unavailable"
    monkeypatch.setattr(view_bot, "_send", AsyncMock())
    assert not await view_bot._analyze_private_impl(7000, 7, CHANNEL)
    assert not state.leased and not state.calls
