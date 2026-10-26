from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome.media_cleanup import REFERENCE_SQL
from gramly_welcome.retention_cleanup import TERMINAL_REFERENCES, prune_terminal

URL = os.getenv("WELCOME_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="Isolated PostgreSQL required")


async def test_media_reference_uses_gin_when_exists_underestimates_absent_key_scan() -> None:
    assert URL
    schema = "media_exists_" + uuid.uuid4().hex
    admin = create_async_engine(URL)
    async with admin.begin() as connection:
        await connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_async_engine(URL, pool_size=1, max_overflow=0,
                                 connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as connection:
            for table in ("content_attachment", "content_setup_media", "welcome_media", "welcome_draft_media"):
                await connection.execute(text(f"CREATE TABLE {table}(storage_key text)"))
            await connection.execute(text("CREATE TABLE broadcast(content jsonb)"))
            await connection.execute(text("CREATE TABLE owner_control_state(storage jsonb)"))
            await connection.execute(text("CREATE TABLE delivery_operation(id bigint PRIMARY KEY,media jsonb,status text)"))
            await connection.execute(text("""INSERT INTO delivery_operation
              SELECT n,jsonb_build_array(jsonb_build_object('storage_key','synthetic-'||n)),
                (ARRAY['scheduled','processing','retry','sent','failed','cancelled'])[1+n%6]
              FROM generate_series(1,300000) n"""))
            await connection.execute(text("CREATE INDEX ix_delivery_operation_media_gin ON delivery_operation USING gin(media jsonb_path_ops)"))
            # High-cardinality JSON descriptors may have no useful frequency
            # statistics. EXISTS then favors a cheap first hit that never comes.
            await connection.execute(text("ALTER TABLE delivery_operation ALTER COLUMN media SET STATISTICS 0"))
            await connection.execute(text("ANALYZE delivery_operation"))

        def nodes(node: dict[str, Any]) -> list[dict[str, Any]]:
            return [node] + [item for child in node.get("Plans", []) for item in nodes(child)]

        parameters = {"key": "absent", "broadcast": json.dumps({"attachments": [{"storage_key": "absent"}]}),
                      "media": json.dumps([{"storage_key": "absent"}])}
        native = "SELECT EXISTS(SELECT 1 FROM delivery_operation WHERE media @> CAST(:media AS jsonb))"
        async with asyncio.timeout(2.5), engine.begin() as connection:
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            await connection.execute(text("SET LOCAL statement_timeout='2s'"))
            await connection.execute(text("SET LOCAL lock_timeout='1s'"))
            await connection.execute(text("SET LOCAL jit=off"))
            native_plan = (await connection.scalar(text("EXPLAIN (FORMAT JSON) " + native), parameters))[0]
            assert any(node.get("Relation Name") == "delivery_operation" and node["Node Type"] == "Seq Scan"
                       for node in nodes(native_plan["Plan"]))
            improved = (await connection.scalar(text(
                "EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) " + REFERENCE_SQL
            ), parameters))[0]
            assert any(node.get("Index Name") == "ix_delivery_operation_media_gin"
                       for node in nodes(improved["Plan"]))
            assert await connection.scalar(text(REFERENCE_SQL), parameters) is False
            # Every delivery state remains a protective reference; an absent
            # object must remain removable. Neither caller may ignore terminals.
            for value in range(1, 7):
                key = "synthetic-" + str(value)
                parameters = {"key": key, "broadcast": json.dumps({"attachments": [{"storage_key": key}]}),
                              "media": json.dumps([{"storage_key": key}])}
                assert await connection.scalar(text(REFERENCE_SQL), parameters) is True
            print(f"synthetic_rows=300000 absent_key_gin_ms={improved['Execution Time']:.3f}")
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        await admin.dispose()


async def test_media_index_recovers_invalid_build_and_covers_all_delivery_states() -> None:
    assert URL
    schema = "media_index_" + uuid.uuid4().hex
    admin = create_async_engine(URL)
    async with admin.begin() as connection:
        await connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_async_engine(URL, connect_args={"server_settings": {"search_path": schema}})
    spec = importlib.util.spec_from_file_location(
        "media_index_migration", Path(__file__).parents[1] / "alembic/versions/0051_retention_query_indexes.py",
    )
    assert spec and spec.loader
    migration: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    def migrate(connection: Any, direction: str) -> None:
        context = MigrationContext.configure(connection)
        migration.op = Operations(context)
        with context.begin_transaction():
            getattr(migration, direction)()

    try:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE channel_membership(id bigint PRIMARY KEY,left_at timestamptz,contact_id bigint,channel_id bigint,status text)"))
            await connection.execute(text("CREATE TABLE delivery_operation(id bigint PRIMARY KEY,media jsonb,status text)"))
            await connection.execute(text("""INSERT INTO delivery_operation
              SELECT n,CASE WHEN n%8=0 THEN '[]'::jsonb ELSE
                jsonb_build_array(jsonb_build_object('storage_key','synthetic-'||(n%10000))) END,
                (ARRAY['scheduled','processing','retry','sent','failed','cancelled'])[1+n%6]
              FROM generate_series(1,100000) n"""))
        # PostgreSQL itself creates an invalid catalog entry after an interrupted
        # concurrent uniqueness build. Never modify system catalogs in the test.
        async with engine.connect() as connection:
            await connection.execution_options(isolation_level="AUTOCOMMIT")
            with pytest.raises(IntegrityError):
                await connection.execute(text(
                    f"CREATE UNIQUE INDEX CONCURRENTLY {migration.INDEXES[0][0]} ON delivery_operation ((media::text))"
                ))
        async with engine.connect() as connection:
            assert await connection.scalar(text(
                "SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"
            ), {"name": migration.INDEXES[0][0]}) is False
            await connection.rollback()
            started = monotonic()
            await connection.run_sync(migrate, "upgrade")
            build_seconds = monotonic() - started
            await connection.run_sync(migrate, "upgrade")  # Explicit rerun is harmless.
            await connection.execute(text("ANALYZE delivery_operation"))
            plan = await connection.scalar(text("""EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON)
              SELECT EXISTS(SELECT 1 FROM delivery_operation
                            WHERE media @> '[{"storage_key":"synthetic-never-present"}]'::jsonb)"""))
            index_definition = await connection.scalar(text(
                "SELECT pg_get_indexdef(to_regclass(:name))"
            ), {"name": migration.INDEXES[0][0]})
            assert "USING gin (media jsonb_path_ops)" in index_definition and " WHERE " not in index_definition

            def indexes(node: dict[str, Any]) -> list[str]:
                return [node.get("Index Name", "")] + [name for child in node.get("Plans", []) for name in indexes(child)]

            assert migration.INDEXES[0][0] in indexes(plan[0]["Plan"])
            assert await connection.scalar(text("SELECT count(*) FROM delivery_operation")) == 100000
            assert await connection.scalar(text("SELECT count(DISTINCT status) FROM delivery_operation")) == 6
            size = await connection.scalar(text("SELECT pg_relation_size(to_regclass(:name))"), {"name": migration.INDEXES[0][0]})
            await connection.commit()
            await connection.run_sync(migrate, "downgrade")
            assert await connection.scalar(text("SELECT to_regclass(:name)"), {"name": migration.INDEXES[0][0]}) is None
            assert await connection.scalar(text("SELECT count(*) FROM delivery_operation")) == 100000
            print(f"synthetic_rows=100000 index_build_seconds={build_seconds:.3f} index_bytes={size} "
                  f"missing_key_execution_ms={plan[0]['Execution Time']:.3f}")
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        await admin.dispose()


async def test_old_left_membership_index_keeps_active_recent_and_protected_rows() -> None:
    assert URL
    schema = "membership_index_" + uuid.uuid4().hex
    admin = create_async_engine(URL)
    async with admin.begin() as connection:
        await connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_async_engine(URL, connect_args={"server_settings": {"search_path": schema}},
                                 pool_size=1, max_overflow=0)
    sessions = async_sessionmaker(engine)
    spec = importlib.util.spec_from_file_location(
        "retention_index_migration", Path(__file__).parents[1] / "alembic/versions/0051_retention_query_indexes.py",
    )
    assert spec and spec.loader
    migration: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    def migrate(connection: Any) -> None:
        context = MigrationContext.configure(connection)
        migration.op = Operations(context)
        with context.begin_transaction():
            migration.upgrade()

    try:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE delivery_operation(id bigint PRIMARY KEY,media jsonb)"))
            await connection.execute(text("CREATE TABLE channel_membership(id bigint PRIMARY KEY,contact_id bigint,channel_id bigint,status text,left_at timestamptz)"))
            await connection.execute(text("CREATE TABLE departure_event(id bigint PRIMARY KEY,contact_id bigint,channel_id bigint)"))
            await connection.execute(text("CREATE INDEX departure_contact ON departure_event(contact_id)"))
            await connection.execute(text("CREATE TABLE delivery_job(id bigint PRIMARY KEY,source_kind text,source_id bigint,status text,UNIQUE(source_kind,source_id))"))
            await connection.execute(text("""INSERT INTO channel_membership
              SELECT n,n,1,CASE WHEN n<=450000 THEN 'active' ELSE 'left' END,
                CASE WHEN n<=451000 THEN NULL WHEN n<=499000 THEN now()-interval '1 day'
                     ELSE now()-interval '9 days' END
              FROM generate_series(1,500000) n"""))
            await connection.execute(text("INSERT INTO departure_event SELECT n,n,1 FROM generate_series(499001,499006) n"))
            # Another channel's departure must not protect this membership.
            await connection.execute(text("INSERT INTO departure_event VALUES(1,499013,2)"))
            await connection.execute(text("INSERT INTO delivery_job SELECT n,'channel_membership',n,'processing' FROM generate_series(499007,499011) n"))
            await connection.execute(text("INSERT INTO delivery_job VALUES(1,'channel_membership',499012,'completed')"))
        async with engine.connect() as connection:
            started = monotonic()
            await connection.run_sync(migrate)
            build_seconds = monotonic() - started
            await connection.run_sync(migrate)
            await connection.execute(text("ANALYZE channel_membership"))
            condition = TERMINAL_REFERENCES["channel_membership"]
            job = " AND NOT EXISTS(SELECT 1 FROM delivery_job j WHERE j.source_kind='channel_membership' AND j.source_id=r.id AND j.status NOT IN ('completed','failed','cancelled'))"
            plan = await connection.scalar(text(
                f"EXPLAIN (FORMAT JSON) SELECT r.id FROM channel_membership r WHERE {condition}{job} ORDER BY r.id LIMIT 1000 FOR UPDATE OF r SKIP LOCKED"
            ), {"cutoff": datetime.now(UTC) - timedelta(days=7)})
            assert "ix_channel_membership_left_retention" in str(plan)
            await connection.commit()
        for requested, expected in ((1000, 250), (500, 250), (73, 73)):
            async with asyncio.timeout(2.5), sessions() as session, session.begin():
                await session.execute(text("SET LOCAL statement_timeout='2s'"))
                await session.execute(text("SET LOCAL lock_timeout='1s'"))
                assert await prune_terminal(session, "channel_membership", datetime.now(UTC), limit=requested) == expected
                await session.rollback()
            async with sessions() as session:
                assert await session.scalar(text("SELECT count(*) FROM channel_membership")) == 500000
        started = monotonic()
        for expected in (250, 250, 250, 239, 0):
            async with asyncio.timeout(2.5), sessions() as session, session.begin():
                await session.execute(text("SET LOCAL statement_timeout='2s'"))
                await session.execute(text("SET LOCAL lock_timeout='1s'"))
                assert await prune_terminal(session, "channel_membership", datetime.now(UTC)) == expected
        delete_seconds = monotonic() - started
        async with sessions() as session:
            values = (await session.execute(text("""SELECT count(*) AS remaining,
              count(*) FILTER(WHERE status='active') AS active,
              count(*) FILTER(WHERE status='left' AND left_at>now()-interval '7 days') AS recent,
              count(*) FILTER(WHERE status='left' AND left_at IS NULL) AS null_date,
              count(*) FILTER(WHERE status='left' AND left_at<now()-interval '7 days') AS protected
              FROM channel_membership"""))).one()
            assert tuple(values) == (499011, 450000, 48000, 1000, 11)
        print(f"synthetic_memberships=500000 deleted=989 index_build_seconds={build_seconds:.3f} "
              f"bounded_full_delete_seconds={delete_seconds:.3f}")
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        await admin.dispose()
