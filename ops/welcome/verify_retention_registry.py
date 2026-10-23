"""Bounded read-only reconciliation. Prints aggregate checkpoints, never identities."""
from __future__ import annotations

import asyncio
import json
import sys
from time import monotonic
from typing import Any

from gramly_welcome.config import get_settings
from gramly_welcome.db import build_engine
from gramly_welcome.models import Contact, ContactRegistry, ManagedBot
from gramly_welcome.retention_stats import contact_digest, registry_ready
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker


async def check(sessions: Any, key: str, progress: dict[str, Any]) -> dict[str, Any]:
    started = monotonic()
    state = dict(progress)

    async def read(statement: Any, parameters: Any = None) -> Any:
        async with asyncio.timeout(2.5), sessions() as session, session.begin():
            await session.execute(text("SET TRANSACTION READ ONLY"))
            await session.execute(text("SET LOCAL statement_timeout='2s'"))
            if not await registry_ready(session, key):
                raise ValueError("Registry/key is not ready; verification refused")
            return await session.execute(statement, parameters or {})

    if "contact_ceiling" not in state:
        state.update(contact_ceiling=(await read(select(Contact.id).order_by(Contact.id.desc()).limit(1))).scalar() or 0,
                     contact_cursor=0, contacts_checked=0, contacts_complete=False,
                     counters_checked=0, counters_complete=False,
                     registered_total=0)
    while monotonic() - started < 42:
        if not state["contacts_complete"]:
            rows = (await read(select(Contact.id, ManagedBot.telegram_id, Contact.telegram_id)
                .join(ManagedBot, ManagedBot.id == Contact.bot_id)
                .where(Contact.id > state["contact_cursor"], Contact.id <= state["contact_ceiling"])
                .order_by(Contact.id).limit(250))).all()
            if not rows:
                state["contacts_complete"] = True
                continue
            digests = {contact_digest(key, bot, user) for _, bot, user in rows}
            present = set((await read(select(ContactRegistry.digest).where(ContactRegistry.digest.in_(digests)))).scalars())
            if digests != present:
                raise ValueError("Live contact registry mismatch; cleanup must stay disabled")
            state["contact_cursor"] = rows[-1][0]
            state["contacts_checked"] += len(rows)
        elif not state["counters_complete"]:
            row = (await read(text("""WITH entries AS (
              SELECT bot_telegram_id,count(*) AS registered FROM contact_registry GROUP BY bot_telegram_id
            ) SELECT count(*) AS counters, coalesce(sum(e.registered),0) AS total,
              count(*) FILTER(WHERE e.registered IS DISTINCT FROM c.registered) AS mismatches
            FROM entries e FULL JOIN contact_registry_counter c USING(bot_telegram_id)"""))).mappings().one()
            if row["mismatches"]:
                raise ValueError("Registry counter mismatch; cleanup must stay disabled")
            state["counters_checked"] = row["counters"]
            state["registered_total"] = int(row["total"])
            state["counters_complete"] = True
        else:
            break
    return state


async def main() -> None:
    settings = get_settings()
    engine = build_engine(settings.model_copy(update={
        "database_url": settings.owner_database_url or settings.database_url,
        "database_pool_size": 1, "database_max_overflow": 0,
    }))
    try:
        async with asyncio.timeout(45):
            result = await check(async_sessionmaker(engine), settings.contact_registry_hmac_key,
                                 json.loads(sys.argv[1]) if len(sys.argv) > 1 else {})
            print(json.dumps(result))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
