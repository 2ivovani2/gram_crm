from __future__ import annotations

import asyncio
import json
import os
import uuid

import pytest
from aiogram.types import User
from cryptography.fernet import Fernet
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome.config import Settings
from gramly_welcome.models import Base, ManagedBot, Owner, Plan
from gramly_welcome.owner_repository import create_managed_bot

DATABASE_URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason="PostgreSQL test database required")


@pytest.mark.parametrize("existing_inactive", [False, True])
async def test_bot_admission_reserves_the_remaining_plan_slot(existing_inactive: bool) -> None:
    assert DATABASE_URL
    schema = "bot_admission_" + uuid.uuid4().hex
    engine = create_async_engine(DATABASE_URL, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(token_encryption_keys=json.dumps({"1": Fernet.generate_key().decode()}))
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add(Owner(id=1, telegram_id=1))
            session.add(Plan(slug="free", display_name="Free", max_bots=1, max_channels=1,
                monthly_delivery_operations=100, media_storage_bytes=1000))
            await session.flush()
            if existing_inactive:
                session.add(ManagedBot(owner_id=1, public_id=uuid.uuid4(), telegram_id=3,
                    display_name="Retained", token_ciphertext="isolated", path_secret="retained",
                    webhook_secret="retained", is_active=False))

        async def register(bot_id: int) -> bool:
            async with sessions() as session:
                try:
                    await create_managed_bot(session, 1, f"{bot_id}:isolated",
                        User(id=bot_id, is_bot=True, first_name="Isolated"), settings)
                except ValueError:
                    await session.rollback()
                    return False
                return True

        accepted = await asyncio.wait_for(asyncio.gather(register(10), register(11)), 3)
        assert sum(accepted) == (0 if existing_inactive else 1)
        async with sessions() as session:
            assert await session.scalar(select(func.count()).select_from(ManagedBot)) == 1
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
