"""Bounded, restartable historical personal-dialog evidence backfill."""
from __future__ import annotations

import argparse
import asyncio
import json
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .db import engine, session_factory

EVIDENCE_SQL = """
SELECT c.id, coalesce(
    c.consented_at,
    (SELECT min(sc.created_at) FROM subscriber_challenge sc
     WHERE sc.contact_id=c.id AND sc.bot_id=c.bot_id),
    (SELECT min(a.granted_at) FROM join_request_activation a
     WHERE a.contact_id=c.id AND a.bot_id=c.bot_id AND a.granted_at IS NOT NULL)
) AS started_at
FROM contact c
WHERE c.id > :cursor AND c.id <= :upper AND c.bot_started
  AND c.personal_dialog_started_at IS NULL
ORDER BY c.id LIMIT 50
"""

# Read a fixed primary-key window. Joining each event through the contact's
# (bot_id, telegram_id) key avoids rescanning a bot's entire inbox per contact.
PRIVATE_EVENTS_SQL = """
WITH events AS MATERIALIZED (
    SELECT id, bot_id, payload, received_at FROM inbox_event
    WHERE id > :cursor AND id <= :event_upper ORDER BY id LIMIT 500
)
SELECT e.id AS event_id, c.id, e.received_at AS started_at
FROM events e LEFT JOIN contact c
  ON c.bot_id=e.bot_id
 AND c.telegram_id=CASE
     WHEN e.payload->'message'->'from'->>'id' ~ '^-?[0-9]{1,18}$'
     THEN (e.payload->'message'->'from'->>'id')::bigint END
 AND c.id <= :upper AND c.bot_started AND c.personal_dialog_started_at IS NULL
 AND e.received_at > now()-interval '30 days'
 AND e.payload->'message'->'chat'->>'type'='private'
 AND e.payload->'message'->'from'->>'id'=e.payload->'message'->'chat'->>'id'
ORDER BY e.id
"""


async def _bounded(session: AsyncSession, *, read_only: bool) -> None:
    # Both the evidence scan and each update transaction keep these limits.
    if read_only:
        await session.execute(text("SET TRANSACTION READ ONLY"))
    await session.execute(text("SET LOCAL statement_timeout = '2s'"))
    await session.execute(text("SET LOCAL lock_timeout = '1s'"))


async def _apply(rows: list[dict[str, Any]]) -> None:
    for offset in range(0, len(rows), 50):
        async with session_factory() as session, session.begin():
            await _bounded(session, read_only=False)
            for row in rows[offset:offset + 50]:
                await session.execute(text(
                    "UPDATE contact SET personal_dialog_started_at=:started "
                    "WHERE id=:id AND personal_dialog_started_at IS NULL"
                ), {"id": row["id"], "started": row["started_at"]})


async def backfill(*, apply: bool = False) -> dict[str, int]:
    async with session_factory() as session, session.begin():
        await _bounded(session, read_only=True)
        upper = int(await session.scalar(text("SELECT coalesce(max(id),0) FROM contact")) or 0)
        event_upper = int(await session.scalar(text("SELECT coalesce(max(id),0) FROM inbox_event")) or 0)
    cursor = scanned = 0
    proven: set[int] = set()
    while cursor < upper:
        async with session_factory() as session, session.begin():
            await _bounded(session, read_only=True)
            rows = (await session.execute(text(EVIDENCE_SQL), {"cursor": cursor, "upper": upper})).mappings().all()
        if not rows:
            break
        scanned += len(rows)
        cursor = int(rows[-1]["id"])
        evidence = [dict(row) for row in rows if row["started_at"] is not None]
        proven.update(int(row["id"]) for row in evidence)
        if apply:
            await _apply(evidence)
    cursor = event_batches = 0
    while cursor < event_upper:
        async with session_factory() as session, session.begin():
            await _bounded(session, read_only=True)
            events = (await session.execute(text(PRIVATE_EVENTS_SQL), {
                "cursor": cursor, "upper": upper, "event_upper": event_upper,
            })).mappings().all()
        if not events:
            break
        cursor = int(events[-1]["event_id"])
        event_batches += 1
        candidates: dict[int, datetime] = {}
        for event in events:
            if event["id"] is None or int(event["id"]) in proven:
                continue
            cid = int(event["id"])
            if cid not in candidates or event["started_at"] < candidates[cid]:
                candidates[cid] = event["started_at"]
        proven.update(candidates)
        if apply:
            await _apply([{"id": cid, "started_at": started} for cid, started in candidates.items()])
    return {"scanned": scanned, "proven": len(proven), "event_batches": event_batches}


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
