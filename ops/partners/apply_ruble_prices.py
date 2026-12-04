"""Owner-approved December grid. Existing invoices, Stars prices and balances stay unchanged."""
from decimal import ROUND_HALF_UP, Decimal

from gramly_partners.circles_models import Author, Clip, Pack
from gramly_partners.models import AdminAudit
from sqlalchemy import or_, select, text, update

PRICES = {10: 2000, 50: 10000, 150: 24000, 500: 60000, 900: 108000}


def usd_cents(rub_cents, rates):
    rub, usd = (Decimal(rates[key]) for key in ("RUB", "USD"))
    if not all(value.is_finite() and value > 0 for value in (rub, usd)):
        raise ValueError("InvalidExchangeRate")
    return int((Decimal(rub_cents) * usd / rub).quantize(Decimal(1), rounding=ROUND_HALF_UP))


async def update_author_prices(session, mapping, rates, *, apply=False, expected=None):
    if not mapping or any(type(old) is not int or type(new) is not int or
                          not 0 < new < old for old, new in mapping.items()):
        raise ValueError("InvalidAuthorPriceReduction")
    await session.execute(text("SET LOCAL lock_timeout='50ms'"))
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    query = select(Author.id, Author.price_cents, Author.rub_price_cents, Author.stars_price).where(
        Author.rub_price_cents.in_(mapping)).order_by(Author.id).limit(1001)
    before = [dict(row._mapping) for row in await session.execute(
        query.with_for_update() if apply else query)]
    if len(before) == 1001:
        raise RuntimeError("CatalogueExceedsBoundedPriceUpdate")
    changes = [{"old_rub_price_cents": old, "rub_price_cents": new,
                "price_cents": usd_cents(new, rates),
                "count": sum(row["rub_price_cents"] == old for row in before)}
               for old, new in mapping.items()]
    if any(change["price_cents"] <= 0 for change in changes):
        raise ValueError("InvalidAuthorUsdPrice")
    if apply:
        if expected is None or before != expected:
            raise RuntimeError("CatalogueChangedSincePreview")
        for change in changes:
            ids = [row["id"] for row in before if row["rub_price_cents"] == change["old_rub_price_cents"]]
            if ids:
                result = await session.execute(update(Author).where(Author.id.in_(ids)).values(
                    rub_price_cents=change["rub_price_cents"], price_cents=change["price_cents"]))
                if result.rowcount != len(ids):
                    raise RuntimeError("AuthorPriceUpdateIncomplete")
        session.add(AdminAudit(actor="codex:explicit-owner-request", action="UPDATE circles author prices",
            resource="circles:authors", reason="Owner-approved author price reduction; USD via CryptoPay cross-rates; "
            "existing invoices, Stars and promotion obligations unchanged", result="success"))
        await session.flush()
    return {"before": before, "changes": changes, "applied": apply,
            "existing_invoices_changed": False, "stars_prices_changed": False}


async def update_prices(session, rates, *, apply=False, expected=None):
    await session.execute(text("SET LOCAL lock_timeout='50ms'"))
    await session.execute(text("SET LOCAL statement_timeout='500ms'"))
    before = {}
    for model in (Pack, Author, Clip):
        fields = [model.id, model.price_cents, model.rub_price_cents, model.stars_price]
        if model is Pack:
            fields += [Pack.kind, Pack.units, Pack.published]
        query = select(*fields).order_by(model.id).limit(1001)
        if model is not Pack:
            query = query.where(or_(model.price_cents.is_not(None), model.rub_price_cents.is_not(None)))
        rows = [dict(row._mapping) for row in await session.execute(query.with_for_update() if apply else query)]
        if len(rows) == 1001:
            raise RuntimeError("CatalogueExceedsBoundedPriceUpdate")
        before[model.__tablename__] = rows
    result = {"packs": [{"units": units, "rub_price_cents": price, "price_cents": usd_cents(price, rates)}
                        for units, price in PRICES.items()],
              "contact": {"rub_price_cents": 5000, "price_cents": usd_cents(5000, rates)},
              "author": {"rub_price_cents": 50000, "price_cents": usd_cents(50000, rates)}}
    if apply:
        if expected is None or before != expected:
            raise RuntimeError("CatalogueChangedSincePreview")
        await session.execute(update(Pack).where(Pack.kind == "views", Pack.units.not_in(PRICES)).values(published=False))
        by_units = {row["units"]: row for row in before[Pack.__tablename__] if row["kind"] == "views"}
        for price in result["packs"]:
            if prior := by_units.get(price["units"]):
                await session.execute(update(Pack).where(Pack.id == prior["id"]).values(**price, published=True))
            else:
                session.add(Pack(kind="views", **price, published=True))
        for model, price in ((Author, result["author"]), (Clip, result["contact"])):
            ids = [row["id"] for row in before[model.__tablename__]]
            await session.execute(update(model).where(model.id.in_(ids)).values(**price))
        session.add(AdminAudit(actor="codex:explicit-owner-request", action="UPDATE circles price grid",
            resource="circles:catalogue", reason="Approved RUB grid; USD via CryptoPay USDT cross-rates; "
            "existing invoices and Stars unchanged", result="success"))
        await session.flush()
    return {"before": before, "new_prices": result, "applied": apply,
            "existing_invoices_changed": False, "stars_prices_changed": False}
