"""Webhook foreign-key inserts must proceed while non-key bot state transactions stay open."""
import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome.bot_diagnostics import record_incident, resolve_incident
from gramly_welcome.join_activation import load_activation_context
from gramly_welcome.models import (
    Base,
    Channel,
    Contact,
    InboxEvent,
    InboxSource,
    JoinRequest,
    JoinRequestActivation,
    ManagedBot,
    Owner,
    OwnerNotification,
)
from gramly_welcome.owner_repository import set_audience_captcha
from gramly_welcome.repository import insert_inbox_event

DATABASE_URL = os.getenv('WELCOME_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason='Local PostgreSQL required')


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['record', 'resolve', 'activation', 'settings'])
async def test_bot_state_transactions_do_not_block_webhook_foreign_keys(action: str) -> None:
    assert DATABASE_URL
    schema = 'webhook_bot_lock_' + uuid.uuid4().hex
    engine = create_async_engine(DATABASE_URL,
        connect_args={'server_settings': {'search_path': schema}}, pool_size=4)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            owner = Owner(telegram_id=1)
            session.add(owner)
            await session.flush()
            bot = ManagedBot(owner_id=owner.id, public_id=uuid.uuid4(), telegram_id=2, display_name='isolated',
                token_ciphertext='test', webhook_secret='test', path_secret='test')
            session.add(bot)
            await session.flush()
            bot_id = bot.id
            if action == 'resolve':
                await record_incident(session, bot_id, 'invalid_bot_token')
            session.add(InboxSource(source_key='fixture', bot_id=bot_id))
            if action == 'activation':
                channel = Channel(bot_id=bot_id, telegram_id=-2, title='isolated')
                contact = Contact(bot_id=bot_id, telegram_id=3)
                session.add_all([channel, contact])
                await session.flush()
                request = JoinRequest(bot_id=bot_id, channel_id=channel.id,
                    contact_id=contact.id, telegram_update_id=10)
                session.add(request)
                await session.flush()
                activation = JoinRequestActivation(public_id=uuid.uuid4(), join_request_id=request.id,
                    bot_id=bot_id, contact_id=contact.id, token_digest='test', due_at=datetime.now(UTC),
                    expires_at=datetime.now(UTC) + timedelta(minutes=5))
                session.add(activation)
                await session.flush()
                activation_id = activation.id
        async with sessions() as diagnostics, diagnostics.begin():
            if action == 'record':
                await record_incident(diagnostics, bot_id, 'invalid_bot_token')
            elif action == 'resolve':
                await resolve_incident(diagnostics, bot_id, 'invalid_bot_token')
            elif action == 'activation':
                assert await load_activation_context(diagnostics, activation_id=activation_id,
                    for_update=True) is not None
            else:
                assert await set_audience_captcha(diagnostics, owner_id=owner.id, bot_id=bot_id,
                    enabled=False) is not None
            # Hold the diagnostics transaction open. Both a preexisting source
            # and a first event must remain independently durable.
            async def ingest(source: str, update_id: int) -> None:
                async with sessions() as session, session.begin():
                    assert await insert_inbox_event(session, source_key=source,
                        update_id=update_id, payload={'update_id': update_id}, bot_id=bot_id)
            await asyncio.wait_for(ingest('fixture', 1), 1)
            await asyncio.wait_for(ingest('new-fixture', 2), 1)
        async with sessions() as session:
            assert len(list(await session.scalars(select(InboxEvent)))) == 2
            assert {r.source_key: r.pending_count for r in await session.scalars(select(InboxSource))} == {
                'fixture': 1, 'new-fixture': 1}
            refreshed = await session.get(ManagedBot, bot_id)
            assert refreshed is not None
            assert ('invalid_bot_token' in refreshed.delivery_issues) == (action == 'record')
            assert len(list(await session.scalars(select(OwnerNotification)))) == (1 if action in {'record', 'resolve'} else 0)
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
