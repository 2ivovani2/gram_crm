"""Exercise migration retries and legacy data preservation in a new local/CI database only."""
import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg


async def main():
    url = os.environ["PARTNERS_MIGRATION_TEST_DATABASE_URL"]
    parts = urlsplit(url.replace("postgresql+asyncpg://", "postgresql://"))
    name = parts.path.lstrip("/")
    if name != "gramly_partners_migration_test" or parts.hostname not in {"127.0.0.1", "localhost", "postgres"}:
        raise ValueError("Use the dedicated local/CI migration test database")
    admin = await asyncpg.connect(urlunsplit(parts._replace(path="/postgres")))
    if await admin.fetchval("SELECT 1 FROM pg_database WHERE datname=$1", name):
        await admin.close()
        raise ValueError("Refusing to overwrite an existing migration test database")
    await admin.execute("CREATE DATABASE " + name)
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PARTNERS_DATABASE_URL": url, "PYTHONPATH": str(root / "services/partners/src")}

    def migrate(target):
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", target],
                       cwd=root / "services/partners", env=env, check=True, capture_output=True)

    connection = None
    try:
        await asyncio.to_thread(migrate, "0001")
        connection = await asyncpg.connect(urlunsplit(parts))
        await connection.execute("""INSERT INTO partners_inbox_event
            (source_key,update_id,actor_telegram_id,payload_ciphertext,status,attempts,due_at,created_at)
            VALUES ('owner',1,101,'fixture','pending',0,now(),now()),
                   ('owner',2,101,'fixture','pending',0,now(),now())""")
        await connection.execute("""INSERT INTO partners_outbox
            (chat_id,method,payload_ciphertext,status,attempts,due_at,created_at)
            VALUES (101,'sendMessage','fixture','pending',0,now(),now()),
                   (101,'sendMessage','fixture','pending',0,now(),now())""")
        # Simulate interruption after a valid first index and a failed second concurrent build.
        await connection.execute("""CREATE INDEX CONCURRENTLY partners_owner_pending_order
            ON partners_inbox_event(actor_telegram_id,id)
            WHERE source_key='owner' AND status IN ('pending','processing')""")
        try:
            await connection.execute("""CREATE UNIQUE INDEX CONCURRENTLY partners_outbox_chat_pending
                ON partners_outbox(chat_id)""")
        except asyncpg.UniqueViolationError:
            pass
        else:
            raise AssertionError("Interrupted-index fixture must leave an invalid index")
        assert await connection.fetchval("""SELECT NOT indisvalid FROM pg_index
            WHERE indexrelid='partners_outbox_chat_pending'::regclass""")
        assert await connection.fetchval("SELECT version_num FROM partners_alembic_version") == "0001"
        await connection.close()
        await asyncio.to_thread(migrate, "0002")
        connection = await asyncpg.connect(urlunsplit(parts))
        indexes = await connection.fetch("""SELECT c.relname,i.indisvalid,pg_get_indexdef(i.indexrelid) AS definition
            FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
            WHERE c.relname IN ('partners_owner_pending_order','partners_outbox_chat_pending')""")
        assert len(indexes) == 2 and all(row["indisvalid"] for row in indexes)
        definitions = {row["relname"]: row["definition"] for row in indexes}
        assert "(actor_telegram_id, id)" in definitions["partners_owner_pending_order"]
        assert "(bot_id, chat_id, id)" in definitions["partners_outbox_chat_pending"]
        assert await connection.fetchval("SELECT count(*) FROM partners_inbox_event") == 2
        assert await connection.fetchval("SELECT count(*) FROM partners_outbox") == 2
        now = datetime.now(UTC)
        rows = {
            "partners_owner": {"id": 1, "telegram_id": 101, "username": "legacy", "first_name": "Legacy", "created_at": now},
            "partners_program": {"id": 1, "slug": "circles", "name": "Legacy", "category_slug": "adult", "category_name": "Adult 18+",
                                     "description": "", "instructions": "", "is_available": True, "owner_share_bps": 7500, "revision": 1},
            "partners_managed_bot": {"id": 1, "owner_id": 1, "telegram_id": 777, "username": "legacy", "title": "Legacy",
                                         "program_id": 1, "status": "active", "revision": 1, "created_at": now},
            "partners_media": {"id": "00000000-0000-0000-0000-000000000001", "storage_key": "test/legacy.mp4",
                                   "size_bytes": 100, "content_type": "video/mp4", "uploaded_by": "legacy", "created_at": now},
            "partners_catalog_item": {"id": 1, "program_id": 1, "title": "Legacy bundle",
                                          "media_id": "00000000-0000-0000-0000-000000000001",
                                          "state": "published", "sort_order": 0, "revision": 1},
            "partners_sale": {"id": 1, "provider_reference": "legacy:test", "owner_id": 1, "bot_id": 1, "program_id": 1,
                                  "program_name": "Legacy", "owner_share_bps": 7500, "buyer_telegram_id": 909,
                                  "buyer_username": "legacy", "gross_cents": 1000, "fee_cents": 100, "owner_cents": 675,
                                  "platform_cents": 225, "status": "confirmed", "is_test": True, "created_at": now},
            "partners_ledger_entry": {"id": 1, "owner_id": 1, "sale_id": 1, "kind": "commission", "amount_cents": 675,
                                          "is_test": True, "created_at": now},
            "partners_payout_request": {"id": 1, "owner_id": 1, "amount_cents": 100, "status": "requested", "is_test": True, "created_at": now},
        }
        for table, values in rows.items():
            if table == "partners_program" and await connection.fetchval("SELECT 1 FROM partners_program WHERE id=1"):
                continue  # The baseline migration already seeds the first programme.
            # Table/column names come exclusively from the fixed fixture above.
            parameters = ",".join("$" + str(index) for index in range(1, len(values) + 1))
            await connection.execute(f"INSERT INTO {table} ({','.join(values)}) VALUES ({parameters})", *values.values())
        await connection.close()
        await asyncio.to_thread(migrate, "head")
        connection = await asyncpg.connect(urlunsplit(parts))
        try:
            row = await connection.fetchrow("SELECT original_amount,is_test,owner_cents,fee_cents FROM partners_sale WHERE id=1")
            assert Decimal(row["original_amount"]) == Decimal("10.00")
            assert row["is_test"] and row["owner_cents"] == 675 and row["fee_cents"] == 100
            assert await connection.fetchval("SELECT count(*) FROM partners_bundle_media WHERE catalog_item_id=1") == 1
            assert await connection.fetchval("SELECT state FROM partners_catalog_item WHERE id=1") == "published"
            assert await connection.fetchval("SELECT valuation_kind FROM partners_ledger_entry WHERE id=1") == "test"
            await connection.execute("""INSERT INTO partners_payout_request
                (id,owner_id,amount_cents,status,is_test,rate_snapshot,attempts,due_at,created_at)
                VALUES (2,1,1000,'approved',false,'{}',0,now(),now())""")
            try:
                await connection.execute("UPDATE partners_ledger_entry SET amount_cents=0 WHERE id=1")
            except asyncpg.RaiseError:
                pass
            else:
                raise AssertionError("Immutable ledger trigger lost during upgrade")
        finally:
            await connection.close()
        print("Interrupted index migration retried; legacy media, test finances and immutable ledger preserved; live states accepted")
    finally:
        if connection is not None and not connection.is_closed():
            await connection.close()
        await admin.execute("DROP DATABASE " + name)
        await admin.close()


if __name__ == "__main__":
    asyncio.run(main())
