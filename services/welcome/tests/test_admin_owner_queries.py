import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_welcome.admin_api import AdminIdentity, owner_detail, owners
from gramly_welcome.models import Base, Channel, Contact, ManagedBot, Owner, Payment, Plan


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("WELCOME_TEST_DATABASE_URL"), reason="PostgreSQL required")
async def test_owner_page_batches_counts_without_cross_owner_or_unpaid_totals() -> None:
    url = os.environ["WELCOME_TEST_DATABASE_URL"]
    assert "_test" in url.rsplit("/", 1)[-1]
    schema = "admin_owner_" + uuid.uuid4().hex
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as session, session.begin():
            session.add_all(Owner(id=i, telegram_id=100+i, last_seen_at=now-timedelta(seconds=i)) for i in range(1,27))
            session.add(Plan(id=1, slug="business", display_name="Business", max_bots=20, max_channels=20,
                monthly_delivery_operations=1000, media_storage_bytes=1000))
            await session.flush()
            session.add_all(ManagedBot(id=i, owner_id=i, public_id=uuid.uuid4(), telegram_id=500+i,
                display_name="Isolated", token_ciphertext="test", webhook_secret="test", path_secret="test") for i in (1,26))
            await session.flush()
            session.add(Channel(id=1, bot_id=1, telegram_id=-1001, title="Channel"))
            session.add_all(Contact(bot_id=i, telegram_id=900+i) for i in (1,26))
            session.add_all([Payment(id=1, owner_id=1, plan_id=1, provider="manual", status="paid", amount_rub=Decimal("15.12")),
                Payment(id=2, owner_id=1, plan_id=1, provider="manual", status="created", amount_rub=Decimal("100.00")),
                Payment(id=3, owner_id=26, plan_id=1, provider="manual", status="paid", amount_rub=Decimal("99.99"))])
        async with sessions() as session:
            sql: list[str] = []
            def capture(_conn: object, _cursor: object, statement: str, _params: object,
                        _context: object, _many: bool) -> None:
                sql.append(statement)
            event.listen(engine.sync_engine, "before_cursor_execute", capture)
            try:
                result = await owners(AdminIdentity(username="operator", groups={"gramly-hello-admin"}), session)
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", capture)
            assert len(sql) == 8
            items = cast(list[dict[str, Any]], result["items"])
            assert result["total"] == 26 and len(items) == 25
            first = items[0]
            assert first["id"] == 1 and first["usage"] == {"bots":1,"channels":1,"contacts":1}
            assert first["paid_rub"] == "15.12"
            assert all(row["id"] != 26 for row in items)
            assert items[1]["usage"] == {"bots":0,"channels":0,"contacts":0}
            assert items[1]["paid_rub"] == "0.00"
            detail = await owner_detail(1, AdminIdentity(username="operator", groups={"gramly-hello-admin"}), session)
            owner = cast(dict[str, Any], detail["owner"])
            assert owner["usage"] == first["usage"] and owner["paid_rub"] == first["paid_rub"]
            assert owner["plan"] == "free" and owner["plan_name"] == "Free"
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
