import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from gramly_partners import admin_api, app_api, media, team
from gramly_partners.circles_models import Category
from gramly_partners.config import Settings
from gramly_partners.db import build_engine
from gramly_partners.models import Base, Owner, Program


@pytest.fixture(scope="session")
def pg_url():
    value = os.environ.get("PARTNERS_TEST_DATABASE_URL", "")
    if not value:
        pytest.skip("Set PARTNERS_TEST_DATABASE_URL to an isolated PostgreSQL database")
    if "_test" not in value.rsplit("/", 1)[-1].split("?")[0]:
        pytest.fail("Refusing destructive fixtures outside a database named *_test*")
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run([sys.executable, "-m", "alembic", "-c", str(root / "alembic.ini"), "upgrade", "head"],
                            env={**os.environ, "PARTNERS_DATABASE_URL": value}, capture_output=True)
    if result.returncode:
        pytest.fail("Isolated PostgreSQL migration failed")
    return value


@pytest_asyncio.fixture
async def app(pg_url):
    import json
    settings = Settings(database_url=pg_url, pilot_owner_ids=[101, 202], interface_bot_token="123456:test-only",
                        token_encryption_keys=json.dumps({"1": Fernet.generate_key().decode()}),
                        mini_app_cookie_secure=False, trusted_proxy_cidrs=["127.0.0.1/32"],
                        admin_proxy_secret="test-admin-proxy-secret-only-00000001",
                        super_admin_sso_username="operator")
    engine = build_engine(settings)
    sessions = async_sessionmaker(engine, expire_on_commit=False, info={"transport_settings": settings})
    async with engine.begin() as connection:
        names = ",".join(table.name for table in Base.metadata.sorted_tables)
        await connection.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
    async with sessions() as session:
        session.add_all([Category(id="female", name="Женская", sort_order=0),
                         Category(id="male", name="Мужская", sort_order=1),
                         Category(id="alt", name="Альтушки", sort_order=2)])
        session.add_all([Owner(id=1, telegram_id=101, first_name="First"),
                         Owner(id=2, telegram_id=202, first_name="Second"),
                         Program(id=1, slug="circles", name="Кружки", is_available=True)])
        await session.flush()
        await session.execute(text("SELECT setval(pg_get_serial_sequence('partners_owner','id'), 2)"))
        await session.execute(text("SELECT setval(pg_get_serial_sequence('partners_program','id'), 1)"))
        await session.commit()
    app = FastAPI()
    app.state.settings, app.state.sessions = settings, sessions
    for router in (app_api.router, admin_api.router, media.router, team.router):
        app.include_router(router)
    yield app
    await engine.dispose()


@pytest_asyncio.fixture
async def client(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)),
                                base_url="https://partners.gramly.tech") as client:
        yield client
