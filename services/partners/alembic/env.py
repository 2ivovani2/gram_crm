import asyncio

from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
from gramly_partners import gateway_models  # noqa: F401 - register hosted tables for schema checks
from gramly_partners.config import get_settings
from gramly_partners.models import Base

config = context.config
config.set_main_option("sqlalchemy.url", get_settings().database_url.replace("%", "%%"))


def migrations(connection):
    context.configure(connection=connection, target_metadata=Base.metadata,
                      version_table="partners_alembic_version")
    with context.begin_transaction():
        context.run_migrations()


async def run():
    engine = async_engine_from_config(config.get_section(config.config_ini_section),
                                      prefix="sqlalchemy.", poolclass=pool.NullPool, hide_parameters=True)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrations)
    finally:
        await engine.dispose()


asyncio.run(run())
