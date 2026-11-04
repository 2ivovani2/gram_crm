"""Owner-authorized private analytics fallback and reconnect; no provider calls."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from telethon import types, utils

from gramly_welcome import view_pool, view_private
from gramly_welcome.crypto import TokenKeyring

CHANNEL = -1001234567890
INVITE = "SyntheticInvite123"


class Session:
    def __init__(self, values: Any) -> None:
        self.values = iter(values)
        self.added: list[Any] = []

    async def __aenter__(self) -> Session:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    def begin(self) -> Session:
        return self

    async def scalar(self, _query: Any) -> Any:
        return next(self.values)

    def add(self, row: Any) -> None:
        self.added.append(row)


@pytest.fixture
def binding(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    encoded = json.dumps({"1": Fernet.generate_key().decode()})
    keys = TokenKeyring.parse(encoded)
    monkeypatch.setattr(view_private, "get_settings", lambda: SimpleNamespace(token_encryption_keys=encoded))
    return SimpleNamespace(id=1, owner_id=7, channel_id=CHANNEL, account_id=1, status="active",
        invite_fingerprint=sha256(INVITE.encode()).hexdigest(), invite_ciphertext=keys.encrypt(INVITE))


@pytest.mark.asyncio
async def test_foreign_owner_without_active_acl_never_leases_or_reconnects(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session([None])
    monkeypatch.setattr(view_private, "session_factory", lambda: session)
    lease, reconnect = AsyncMock(), AsyncMock()
    monkeypatch.setattr(view_private, "lease_account", lease)
    monkeypatch.setattr(view_private, "connect_private", reconnect)
    with pytest.raises(view_private.PrivateChannelError):
        await view_private.analyze_saved_private(99, CHANNEL)
    lease.assert_not_called()
    reconnect.assert_not_called()


@pytest.mark.asyncio
async def test_existing_membership_fallback_reads_without_join_or_rebinding(monkeypatch: pytest.MonkeyPatch, binding: SimpleNamespace) -> None:
    session = Session([binding, 1])
    monkeypatch.setattr(view_private, "session_factory", lambda: session)
    entity = SimpleNamespace(broadcast=True, title="Synthetic")
    client = SimpleNamespace(get_entity=AsyncMock(return_value=entity))

    async def call(_request: Any) -> SimpleNamespace:
        return SimpleNamespace(full_chat=SimpleNamespace(participants_count=12))

    class Client:
        get_entity = client.get_entity
        __call__ = staticmethod(call)

    @asynccontextmanager
    async def lease(**kwargs: Any) -> AsyncIterator[Any]:
        assert kwargs == {"private_channel_id": CHANNEL}
        yield 20, Client()

    reconnect, collect = AsyncMock(), AsyncMock(return_value=True)
    monkeypatch.setattr(view_private, "lease_account", lease)
    monkeypatch.setattr(view_private, "connect_private", reconnect)
    monkeypatch.setattr(view_private, "collect_one", collect)
    monkeypatch.setattr(utils, "get_peer_id", lambda _entity: CHANNEL)
    assert (await view_private.analyze_saved_private(7, CHANNEL))[:2] == ("Synthetic", 12)
    reconnect.assert_not_awaited()
    collect.assert_awaited_once()
    assert binding.account_id == 1


@pytest.mark.asyncio
async def test_request_time_repair_uses_only_owner_encrypted_canonical_invite(monkeypatch: pytest.MonkeyPatch, binding: SimpleNamespace) -> None:
    session = Session([binding])
    monkeypatch.setattr(view_private, "session_factory", lambda: session)

    @asynccontextmanager
    async def lease(**kwargs: Any) -> AsyncIterator[Any]:
        assert kwargs == {"private_channel_id": CHANNEL}
        raise view_pool.PrivateBindingUnavailable("synthetic unavailable")
        yield

    observed = datetime.now(UTC)
    reconnect = AsyncMock(return_value=(CHANNEL, "Synthetic", 12, observed))
    monkeypatch.setattr(view_private, "lease_account", lease)
    monkeypatch.setattr(view_private, "connect_private", reconnect)
    assert await view_private.analyze_saved_private(7, CHANNEL) == ("Synthetic", 12, observed)
    reconnect.assert_awaited_once_with(7, INVITE, expected_channel_id=CHANNEL)


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", ["missing_ciphertext", "fingerprint", "url_instead_of_hash"])
async def test_missing_or_invalid_stored_authority_never_reconnects(monkeypatch: pytest.MonkeyPatch, binding: SimpleNamespace, corruption: str) -> None:
    if corruption == "missing_ciphertext":
        binding.invite_ciphertext = ""
    elif corruption == "fingerprint":
        binding.invite_fingerprint = "0" * 64
    else:
        encoded = json.dumps({"1": Fernet.generate_key().decode()})
        monkeypatch.setattr(view_private, "get_settings", lambda: SimpleNamespace(token_encryption_keys=encoded))
        binding.invite_ciphertext = TokenKeyring.parse(encoded).encrypt("https://t.me/+" + INVITE)
    monkeypatch.setattr(view_private, "session_factory", lambda: Session([binding]))

    @asynccontextmanager
    async def lease(**_kwargs: Any) -> AsyncIterator[Any]:
        raise view_pool.PrivateBindingUnavailable("synthetic unavailable")
        yield

    reconnect = AsyncMock()
    monkeypatch.setattr(view_private, "lease_account", lease)
    monkeypatch.setattr(view_private, "connect_private", reconnect)
    with pytest.raises(view_private.PrivateChannelError, match="новое приглашение"):
        await view_private.analyze_saved_private(7, CHANNEL)
    reconnect.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["hello_priority", "busy", "flood_wait"])
async def test_operational_denial_never_triggers_rejoin(monkeypatch: pytest.MonkeyPatch, binding: SimpleNamespace, reason: str) -> None:
    monkeypatch.setattr(view_private, "session_factory", lambda: Session([binding]))

    @asynccontextmanager
    async def lease(**_kwargs: Any) -> AsyncIterator[Any]:
        raise view_pool.ViewPoolError(reason)
        yield

    reconnect = AsyncMock()
    monkeypatch.setattr(view_private, "lease_account", lease)
    monkeypatch.setattr(view_private, "connect_private", reconnect)
    with pytest.raises(view_private.PrivateChannelError):
        await view_private.analyze_saved_private(7, CHANNEL)
    reconnect.assert_not_called()


@pytest.mark.asyncio
async def test_rebind_channel_mismatch_stops_before_collect_or_binding_write(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session([None])
    monkeypatch.setattr(view_private, "session_factory", lambda: session)
    entity = SimpleNamespace(broadcast=True)
    client = AsyncMock(return_value=types.ChatInviteAlready(chat=entity))

    @asynccontextmanager
    async def lease(*_args: Any, **_kwargs: Any) -> AsyncIterator[Any]:
        yield 20, client

    collect = AsyncMock()
    monkeypatch.setattr(view_private, "lease_account", lease)
    monkeypatch.setattr(view_private, "_link_event", AsyncMock(return_value=False))
    monkeypatch.setattr(view_private, "collect_one", collect)
    monkeypatch.setattr(utils, "get_peer_id", lambda _entity: CHANNEL + 1)
    with pytest.raises(view_private.PrivateChannelError):
        await view_private.connect_private(7, INVITE, expected_channel_id=CHANNEL)
    assert client.await_count == 1 and not session.added
    collect.assert_not_called()


@pytest.mark.asyncio
async def test_rebind_never_reactivates_grant_revoked_during_provider_io(monkeypatch: pytest.MonkeyPatch, binding: SimpleNamespace) -> None:
    binding.status = "lost_access"
    session = Session([None, binding])
    monkeypatch.setattr(view_private, "session_factory", lambda: session)
    entity = SimpleNamespace(broadcast=True, title="Synthetic")
    client = AsyncMock(side_effect=[types.ChatInviteAlready(chat=entity), SimpleNamespace(full_chat=SimpleNamespace(participants_count=12))])

    @asynccontextmanager
    async def lease(*_args: Any, **_kwargs: Any) -> AsyncIterator[Any]:
        yield 20, client

    monkeypatch.setattr(view_private, "lease_account", lease)
    monkeypatch.setattr(view_private, "_link_event", AsyncMock(return_value=False))
    monkeypatch.setattr(view_private, "collect_one", AsyncMock(return_value=True))
    monkeypatch.setattr(utils, "get_peer_id", lambda _entity: CHANNEL)
    with pytest.raises(view_private.PrivateChannelError):
        await view_private.connect_private(7, INVITE, expected_channel_id=CHANNEL)
    assert binding.status == "lost_access" and binding.account_id == 1 and not session.added


@pytest.mark.asyncio
async def test_private_membership_exhaustion_is_distinct_from_busy_and_hello(monkeypatch: pytest.MonkeyPatch) -> None:
    import gramly_welcome.hello_capacity as capacity
    monkeypatch.setattr(capacity, "view_capacity_available", AsyncMock(return_value=False))
    factory = AsyncMock()
    monkeypatch.setattr(view_pool, "session_factory", factory)
    with pytest.raises(view_pool.ViewPoolError) as error:
        async with view_pool.lease_account(private_channel_id=CHANNEL):
            pytest.fail("Denied capacity must not yield a client")
    assert not isinstance(error.value, view_pool.PrivateBindingUnavailable)
    factory.assert_not_called()

    monkeypatch.setattr(capacity, "view_capacity_available", AsyncMock(return_value=True))
    for healthy_binding_exists in (False, True):
        monkeypatch.setattr(view_pool, "session_factory", lambda present=healthy_binding_exists: Session([None, present]))
        expected = view_pool.ViewPoolError if healthy_binding_exists else view_pool.PrivateBindingUnavailable
        with pytest.raises(expected) as error:
            async with view_pool.lease_account(private_channel_id=CHANNEL):
                pytest.fail("No available membership must not yield a client")
        assert isinstance(error.value, view_pool.PrivateBindingUnavailable) != healthy_binding_exists
