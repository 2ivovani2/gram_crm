"""Apply the approved Stars grid to existing view packs; invoices retain their snapshots."""
import argparse
import asyncio
import json

from gramly_partners.circles_models import Pack
from gramly_partners.config import get_settings
from gramly_partners.db import build_session_factory
from sqlalchemy import select, text

PRICES = {10: 7, 20: 13, 100: 65, 1000: 600}


async def update_prices(session, *, apply=False):
    await session.execute(text("SET LOCAL lock_timeout='250ms'"))
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    query = select(Pack).where(Pack.kind == "views", Pack.units.in_(PRICES)).order_by(Pack.units)
    rows = list(await session.scalars(query.with_for_update() if apply else query))
    if {row.units for row in rows} != PRICES.keys() or not all(row.published for row in rows):
        raise RuntimeError("ApprovedPublishedPacksMissing")
    result = [{"units": row.units, "old_stars": row.stars_price, "new_stars": PRICES[row.units]} for row in rows]
    if apply:
        for row in rows:
            row.stars_price = PRICES[row.units]
    return result


async def main(apply):
    sessions = build_session_factory(get_settings())
    async with sessions() as session, session.begin():
        rows = await update_prices(session, apply=apply)
    print(json.dumps({"applied": apply, "packs": rows, "existing_invoices_changed": False}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    asyncio.run(main(parser.parse_args().apply))
