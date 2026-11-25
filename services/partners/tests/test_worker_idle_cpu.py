from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from gramly_partners import circles_payments, payments, worker
from gramly_partners.crypto import TokenKeyring
from gramly_partners.models import InboxEvent, Outbox, utcnow


def test_claim_statement_cache_is_bounded_and_separates_lanes_and_pause():
    query, _ = worker.claim_statements(Outbox, False, 'reply')
    assert query is worker.claim_statements(Outbox, False, 'reply')[0]
    assert query is not worker.claim_statements(Outbox, True, 'reply')[0]
    assert query is not worker.claim_statements(Outbox, False, 'payment')[0]
    assert worker.claim_statements.cache_info().maxsize == 32


async def test_cached_claim_uses_fresh_time_and_lease(app, monkeypatch):
    sessions = app.state.sessions
    keys = TokenKeyring.parse(app.state.settings.token_encryption_keys)
    now = utcnow()
    async with sessions() as session, session.begin():
        row = InboxEvent(source_key='owner', actor_telegram_id=101, update_id=123,
                         payload_ciphertext=keys.encrypt('{}'), due_at=now + timedelta(seconds=10))
        session.add(row)
    monkeypatch.setattr(worker, 'utcnow', lambda: now)
    assert await worker.claim(sessions, InboxEvent, 60, lane='owner') is None
    later = now + timedelta(seconds=20)
    monkeypatch.setattr(worker, 'utcnow', lambda: later)
    claimed = await worker.claim(sessions, InboxEvent, 60, lane='owner')
    assert claimed[0] == row.id
    async with sessions() as session:
        current = await session.scalar(select(InboxEvent).where(InboxEvent.id == row.id))
        assert current.lease_until == later + timedelta(seconds=60)


async def test_financial_tick_reuses_borrowed_http_client_without_closing(monkeypatch):
    client = SimpleNamespace(aclose=AsyncMock())
    def forbidden(*args, **kwargs):
        pytest.fail('A borrowed HTTP pool was replaced')
    monkeypatch.setattr(payments.httpx, 'AsyncClient', forbidden)
    seen = []
    async def crypto_step(sessions, settings, crypto, keyring):
        seen.append(crypto.client)
        return False
    monkeypatch.setattr(payments, '_crypto_event_step', crypto_step)
    for name in ['_payout_step', '_invoice_step', '_stars_receipt_step']:
        monkeypatch.setattr(payments, name, AsyncMock(return_value=False))
    for name in ['step', 'stars_invoice_step']:
        monkeypatch.setattr(circles_payments, name, AsyncMock(return_value=False))
    settings = SimpleNamespace(crypto_pay_api_token='', crypto_pay_api_base_url='https://example.invalid')
    for _ in range(2):
        assert not await payments.tick(None, settings, None, None, client=client)
    assert seen == [client, client]
    client.aclose.assert_not_awaited()
