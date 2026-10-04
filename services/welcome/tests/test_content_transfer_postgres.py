from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome import content_service
from gramly_welcome.bot_transfer import transfer_bot
from gramly_welcome.models import Base, ContentFlow, ContentFlowVersion, ContentStep, ManagedBot, Owner, Plan

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="PostgreSQL test database required")


@pytest.mark.parametrize("native_lock", [False, True])
async def test_transfer_serializes_publication_without_owner_lock_inversion(
    native_lock: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert DATABASE_URL
    schema = "content_transfer_" + uuid.uuid4().hex
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    authorized, release = asyncio.Event(), asyncio.Event()
    original_limit = content_service.owner_flow_step_limit
    publisher = mover = None

    async def paused_limit(*args):  # type: ignore[no-untyped-def]
        if not native_lock:
            authorized.set()
            await release.wait()
        return await original_limit(*args)

    monkeypatch.setattr(content_service, "owner_flow_step_limit", paused_limit)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add_all([Owner(id=1, telegram_id=1), Owner(id=2, telegram_id=2),
                Plan(slug="free", display_name="Free", max_bots=15, max_channels=150,
                     monthly_delivery_operations=1000, media_storage_bytes=1000)])
            await session.flush()
            session.add(ManagedBot(id=1, owner_id=1, public_id=uuid.uuid4(), telegram_id=3,
                display_name="Isolated", token_ciphertext="isolated", webhook_secret="isolated", path_secret="isolated"))
            await session.flush()
            session.add(ContentFlow(id=1, bot_id=1, name="Isolated", kind="welcome"))
            await session.flush()
            session.add_all([ContentFlowVersion(id=1, flow_id=1, version=1, status="published", author_telegram_id=1),
                ContentFlowVersion(id=2, flow_id=1, version=2, status="draft", author_telegram_id=1)])
            await session.flush()
            session.add(ContentStep(id=1, version_id=2, position=0, payload={"type":"text","text":"Prepared"}))

        async def publish() -> None:
            async with sessions() as session:
                if native_lock:
                    await session.scalar(select(Owner.id).where(Owner.id == 1).with_for_update(key_share=True))
                    authorized.set()
                    await release.wait()
                await content_service.publish_draft(session, 1, 2)

        async def move() -> None:
            async with sessions() as session:
                await transfer_bot(session, bot_id=1, target_owner_id=2, admin_username="test", reason="Isolated")
                await session.commit()

        publisher = asyncio.create_task(publish())
        await asyncio.wait_for(authorized.wait(), 2)
        mover = asyncio.create_task(move())
        await asyncio.sleep(0.1)
        assert not mover.done(), "handoff committed while old-owner publication remained authorized"
        release.set()
        await asyncio.wait_for(asyncio.gather(publisher, mover), 3)
        async with sessions() as session:
            assert await session.scalar(select(ManagedBot.owner_id)) == 2
            assert await session.scalar(select(ContentFlowVersion.status).where(ContentFlowVersion.id == 2)) == "published"
            with pytest.raises(content_service.ContentValidationError):
                await content_service.publish_draft(session, 1, 2)
    finally:
        release.set()
        for task in (publisher, mover):
            if task and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (publisher, mover) if task), return_exceptions=True)
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
