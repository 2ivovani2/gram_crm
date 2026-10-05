"""Bounded, restartable historical personal-dialog evidence backfill."""
from __future__ import annotations

import argparse
import asyncio
import json

from sqlalchemy import text

from .db import engine, session_factory

EVIDENCE_SQL = """
SELECT c.id, coalesce(
    c.consented_at,
    (SELECT min(sc.created_at) FROM subscriber_challenge sc
     WHERE sc.contact_id=c.id AND sc.bot_id=c.bot_id),
    (SELECT min(a.granted_at) FROM join_request_activation a
     WHERE a.contact_id=c.id AND a.bot_id=c.bot_id AND a.granted_at IS NOT NULL),
    (SELECT min(i.received_at) FROM inbox_event i
     WHERE i.bot_id=c.bot_id AND i.received_at > now()-interval '30 days'
       AND i.payload->'message'->'chat'->>'type'='private'
       AND i.payload->'message'->'from'->>'id'=c.telegram_id::text
       AND i.payload->'message'->'chat'->>'id'=c.telegram_id::text)
) AS started_at
FROM contact c
WHERE c.id > :cursor AND c.id <= :upper AND c.bot_started
  AND c.personal_dialog_started_at IS NULL
ORDER BY c.id LIMIT 50
"""


async def backfill(*, apply: bool = False) -> dict[str, int]:
    async with session_factory() as session:
        upper = int(await session.scalar(text("SELECT coalesce(max(id),0) FROM contact")) or 0)
    cursor = scanned = proven = 0
    while cursor < upper:
        async with session_factory() as session, session.begin():
            if not apply:
                await session.execute(text("SET TRANSACTION READ ONLY"))
            await session.execute(text("SET LOCAL statement_timeout = '2s'"))
            await session.execute(text("SET LOCAL lock_timeout = '1s'"))
            rows = (await session.execute(text(EVIDENCE_SQL), {"cursor": cursor, "upper": upper})).mappings().all()
            if not rows:
                break
            scanned += len(rows)
            cursor = int(rows[-1]["id"])
            for row in rows:
                if row["started_at"] is None:
                    continue
                proven += 1
                if apply:
                    await session.execute(text(
                        "UPDATE contact SET personal_dialog_started_at=:started "
                        "WHERE id=:id AND personal_dialog_started_at IS NULL"
                    ), {"id": row["id"], "started": row["started_at"]})
    return {"scanned": scanned, "proven": proven}


def run() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    async def main() -> None:
        try:
            print(json.dumps(await backfill(apply=args.apply)))
        finally:
            await engine.dispose()

    asyncio.run(main())


if __name__ == "__main__":
    run()
