"""Runtime-only retention release gate: isolated schema, synthetic IDs, no Telegram."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from gramly_welcome.config import get_settings
from gramly_welcome.models import (
    Base,
    Channel,
    Contact,
    ContentFlow,
    ContentFlowVersion,
    ContentStep,
    DeliveryHistoryDaily,
    DeliveryOperation,
    DeliveryOperationHistoryDaily,
    FlowDelivery,
    FlowReceipt,
    InboxEvent,
    InboxReceipt,
    ManagedBot,
    Owner,
)
from gramly_welcome.repository import insert_inbox_event
from gramly_welcome.retention_cleanup import archive_batch, prune_contacts
from gramly_welcome.retention_stats import (
    backfill_contact_registry,
    contacts_ever_query,
)
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def main():
    url = make_url(
        os.getenv("WELCOME_TEST_DATABASE_URL") or get_settings().database_url
    )
    assert url.database == "gramly_welcome_staging", (
        "Synthetic gate requires staging DB"
    )
    url = url.set(host="gramly-crm-postgres-rw.gramly-crm.svc.cluster.local", port=5432)
    schema = "retention_smoke_" + uuid4().hex
    engine = create_async_engine(
        url,
        pool_size=1,
        max_overflow=0,
        connect_args={
            "server_settings": {"search_path": schema, "statement_timeout": "2000"}
        },
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    old = now - timedelta(days=9)
    key = "synthetic-registry-key-at-least-32-bytes"
    checks = 0
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add(Owner(id=1, telegram_id=1))
            await session.flush()
            session.add(
                ManagedBot(
                    id=1,
                    public_id=uuid4(),
                    owner_id=1,
                    telegram_id=10,
                    display_name="Synthetic",
                    token_ciphertext="synthetic",
                    path_secret="synthetic",
                    webhook_secret="synthetic",
                )
            )
            await session.flush()
            session.add_all(
                [
                    Channel(connection_enabled=True, is_active=True, id=1, bot_id=1, telegram_id=-1, title="Synthetic"),
                    ContentFlow(id=1, bot_id=1, name="Synthetic", kind="welcome"),
                    Contact(id=1, bot_id=1, telegram_id=20, bot_started=True),
                    Contact(id=2, bot_id=1, telegram_id=21, last_seen_at=old),
                ]
            )
            await session.flush()
            session.add(
                ContentFlowVersion(
                    id=1, flow_id=1, version=1, status="published", author_telegram_id=1
                )
            )
            await session.flush()
            session.add(ContentStep(id=1, version_id=1, position=0, payload={}))
        async with sessions() as session, session.begin():
            assert await backfill_contact_registry(session, key) == 2
            assert await backfill_contact_registry(session, key) == 0
            assert await session.scalar(select(contacts_ever_query())) == 2
            assert await prune_contacts(session, now, key) == 1
            assert await session.scalar(select(contacts_ever_query())) == 2
            assert await session.get(Contact, 1)
            assert await session.get(Contact, 2) is None
            checks += 7
        async with sessions() as session, session.begin():
            session.add_all(
                [
                    FlowDelivery(
                        id=1,
                        bot_id=1,
                        channel_id=1,
                        contact_id=1,
                        version_id=1,
                        event_key="terminal",
                        status="completed",
                        created_at=old,
                        completed_at=old,
                    ),
                    FlowDelivery(
                        id=2,
                        bot_id=1,
                        channel_id=1,
                        contact_id=1,
                        version_id=1,
                        event_key="live",
                        status="processing",
                        created_at=old,
                    ),
                ]
            )
            await session.flush()
            session.add(
                DeliveryOperation(
                    id=1,
                    flow_delivery_id=1,
                    step_id=1,
                    position=0,
                    operation_type="text",
                    status="sent",
                    due_at=old,
                    payload={"text": "synthetic"},
                )
            )
            await session.flush()
            session.add_all(
                [
                    DeliveryOperation(
                        id=2,
                        flow_delivery_id=1,
                        step_id=1,
                        position=1,
                        depends_on_operation_id=1,
                        operation_type="text",
                        status="sent",
                        due_at=old,
                    ),
                    DeliveryOperation(
                        id=3,
                        flow_delivery_id=2,
                        step_id=1,
                        position=0,
                        operation_type="text",
                        status="scheduled",
                        due_at=old,
                    ),
                ]
            )
            session.add(
                InboxEvent(
                    source_key="bot:1",
                    update_id=123,
                    bot_id=1,
                    payload={"synthetic": True},
                    status="completed",
                    received_at=old,
                )
            )
        for _ in range(2):
            async with sessions() as session, session.begin():
                assert await archive_batch(session, "operations", now, limit=2) == 2
                checks += 1
        async with sessions() as session, session.begin():
            assert await archive_batch(session, "flows", now) == 1
            assert await archive_batch(session, "flows", now) == 0
            assert await session.get(FlowDelivery, 2)
            assert await session.get(DeliveryOperation, 3)
            assert await session.get(FlowReceipt, (1, "terminal"))
            assert (
                await session.scalar(select(func.sum(DeliveryHistoryDaily.count))) == 1
            )
            assert (
                await session.scalar(
                    select(func.sum(DeliveryOperationHistoryDaily.count))
                )
                == 2
            )
            assert await archive_batch(session, "inbox", now) == 1
            assert await session.get(InboxReceipt, ("bot:1", 123))
            assert not await insert_inbox_event(
                session,
                source_key="bot:1",
                update_id=123,
                payload={"synthetic": True},
                bot_id=1,
            )
            checks += 10
        print(
            json.dumps(
                {
                    "retention_staging_checks": checks,
                    "synthetic_only": True,
                    "telegram_calls": 0,
                    "pool_size": 1,
                    "overflow": 0,
                    "sql_timeout_seconds": 2,
                }
            )
        )
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
