"""Reprice existing RUB products in Stars; issued invoices retain their snapshots."""
from decimal import ROUND_CEILING, Decimal

from gramly_partners.circles_models import Author, Clip, Pack
from gramly_partners.models import AdminAudit
from sqlalchemy import select, text, update


def stars_price(rub_cents, rates, stars_usd_rate):
    if type(rub_cents) is not int or rub_cents <= 0:
        raise ValueError("InvalidRubPrice")
    rub, usd, star = (Decimal(str(value)) for value in (rates["RUB"], rates["USD"], stars_usd_rate))
    if not all(value.is_finite() and value > 0 for value in (rub, usd, star)):
        raise ValueError("InvalidStarsConversionRate")
    # Use merchant reward value, not the region-dependent retail price of Stars.
    amount = int((Decimal(rub_cents) * usd / (100 * rub * star)).to_integral_value(rounding=ROUND_CEILING))
    if not 1 <= amount <= 100000:
        raise ValueError("StarsPriceOutsideInvoiceLimits")
    return amount


async def update_prices(session, rates, stars_usd_rate, *, apply=False, expected=None):
    await session.execute(text("SET LOCAL lock_timeout='50ms'"))
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    before, changes = {}, {}
    for model in (Pack, Author, Clip):
        fields = [model.id, model.price_cents, model.rub_price_cents, model.stars_price]
        if model is Pack:
            fields += [Pack.kind, Pack.units, Pack.published]
        query = select(*fields).where(model.rub_price_cents.is_not(None)).order_by(model.id).limit(1001)
        rows = [dict(row._mapping) for row in await session.execute(query.with_for_update() if apply else query)]
        if len(rows) == 1001:
            raise RuntimeError("CatalogueExceedsBoundedPriceUpdate")
        before[model.__tablename__] = rows
        changes[model.__tablename__] = [{"id": row["id"], "stars_price": stars_price(
            row["rub_price_cents"], rates, stars_usd_rate)} for row in rows]
    if apply:
        if expected is None or before != expected:
            raise RuntimeError("CatalogueChangedSincePreview")
        for model in (Pack, Author, Clip):
            for row in changes[model.__tablename__]:
                result = await session.execute(update(model).where(model.id == row["id"]).values(
                    stars_price=row["stars_price"]))
                if result.rowcount != 1:
                    raise RuntimeError("StarsPriceUpdateIncomplete")
        session.add(AdminAudit(actor="codex:explicit-owner-request", action="UPDATE circles Stars prices",
            resource="circles:catalogue", reason="Current RUB prices converted via recorded CryptoPay cross-rate "
            f"and USD reward per Star {stars_usd_rate}; rounded up; issued invoices unchanged", result="success"))
        await session.flush()
    return {"before": before, "changes": changes, "applied": apply, "existing_invoices_changed": False}
