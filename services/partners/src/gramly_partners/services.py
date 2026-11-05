import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Request
from sqlalchemy import Select, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    AdminAudit,
    IdempotencyRecord,
    LedgerEntry,
    ManagedBot,
    Owner,
    PayoutRequest,
    Program,
    Sale,
    StartEvent,
)

MOSCOW = ZoneInfo("Europe/Moscow")


def usd(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f}"


def cents(amount: Decimal | str) -> int:
    try:
        value = Decimal(amount)
        if not value.is_finite() or value != value.quantize(Decimal("0.01")):
            raise ValueError
        result = int(value * 100)
        if abs(result) > 999_999_999_999:
            raise ValueError
        return result
    except (ValueError, ArithmeticError):
        raise HTTPException(422, "Укажите сумму USD с точностью до цента") from None


def split_sale(gross: int, fee: int, share: int) -> tuple[int, int]:
    if gross <= 0 or not 0 <= fee <= gross or not 0 <= share <= 10000:
        raise HTTPException(422, "Некорректная сумма или доля программы")
    net = gross - fee
    owner = int((Decimal(net) * Decimal(share) / 10000).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return owner, net - owner


async def mutate(request: Request, session: AsyncSession, scope: str, body: dict,
                 operation: Callable[[], Awaitable[dict]], *, actor: str | None = None,
                 reason: str = "", resource: str = "") -> dict:
    key = request.headers.get("Idempotency-Key", "")
    if not 8 <= len(key) <= 128 or any(ord(c) < 32 for c in key):
        raise HTTPException(422, "Требуется Idempotency-Key длиной 8–128 символов")
    fingerprint = hashlib.sha256(json.dumps({"path": request.url.path, "body": body}, sort_keys=True,
                                            separators=(",", ":")).encode()).hexdigest()
    # A transaction-scoped lock serializes duplicate requests without an incomplete committed receipt.
    await session.execute(text("SET LOCAL lock_timeout = '2s'"))
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                          {"key": scope + ":" + key})
    previous = await session.get(IdempotencyRecord, (scope, key))
    if previous:
        if previous.request_hash != fingerprint:
            raise HTTPException(409, "Этот ключ уже использован для другого действия")
        return previous.response or {}
    result = await operation()
    session.add(IdempotencyRecord(scope=scope, key=key, request_hash=fingerprint, response=result))
    if actor:
        session.add(AdminAudit(actor=actor, action=request.method + " " + request.url.path,
                               resource=resource, reason=reason or "Тестовое административное действие"))
    await session.commit()
    return result


def check_revision(row: Any, revision: int) -> None:
    if row.revision != revision:
        raise HTTPException(409, "Настройки изменились. Загрузите актуальную версию")


def program_json(row: Program) -> dict:
    return {"id": row.id, "slug": row.slug, "name": row.name, "description": row.description,
            "instructions": row.instructions, "category": {"slug": row.category_slug, "name": row.category_name},
            "is_available": row.is_available, "owner_share_bps": row.owner_share_bps, "revision": row.revision}


async def bots_json(session: AsyncSession, rows: list[ManagedBot]) -> list[dict]:
    from .content import current_assignment_conditions, next_boundary
    from .content_models import BundleAssignment, ContentCycle
    from .models import CatalogItem, ProgramAssignment

    if not rows:
        return []
    programs = dict((await session.execute(select(Program.id, Program.name).where(
        Program.id.in_({row.program_id for row in rows})))).all())
    instances = dict((await session.execute(select(ProgramAssignment.bot_id, ProgramAssignment.id).where(
        ProgramAssignment.bot_id.in_([row.id for row in rows]), ProgramAssignment.ended_at.is_(None)))).all())
    assigned, pending = {}, {}
    if instances:
        assigned = dict((await session.execute(select(BundleAssignment.instance_id, func.count(BundleAssignment.id)).join(
            CatalogItem, CatalogItem.id == BundleAssignment.bundle_id).where(
                BundleAssignment.instance_id.in_(instances.values()), *current_assignment_conditions())
            .group_by(BundleAssignment.instance_id))).all())
        pending = dict((await session.execute(select(ContentCycle.instance_id, func.sum(ContentCycle.target - ContentCycle.assigned))
            .where(ContentCycle.instance_id.in_(instances.values()), ContentCycle.status == "pending")
            .group_by(ContentCycle.instance_id))).all())
    boundary = next_boundary(datetime.now(UTC)).isoformat()
    return [{"instance_id": instances.get(row.id), "assigned_bundles": int(assigned.get(instances.get(row.id), 0)),
             "pending_bundles": int(pending.get(instances.get(row.id), 0)),
             "next_cycle_at": boundary if row.id in instances and row.status == "active" else None,
             "id": row.id, "telegram_id": row.telegram_id, "username": row.username, "title": row.title,
             "status": row.status, "program_id": row.program_id, "program_name": programs.get(row.program_id, ""),
             "revision": row.revision, "last_error_code": row.last_error_code, "owner_id": row.owner_id} for row in rows]


async def bot_json(session: AsyncSession, row: ManagedBot) -> dict:
    return (await bots_json(session, [row]))[0]


async def owner_bot(session: AsyncSession, owner_id: int, bot_id: int, *, lock: bool = False) -> ManagedBot:
    query = select(ManagedBot).where(ManagedBot.id == bot_id, ManagedBot.owner_id == owner_id)
    row = await session.scalar(query.with_for_update() if lock else query)
    if not row:
        raise HTTPException(404, "Бот не найден")
    return row


def sale_json(row: Sale, bot: ManagedBot) -> dict:
    return {"id": row.id, "created_at": row.created_at.isoformat(), "bot_id": row.bot_id,
            "bot_title": bot.title, "program_name": row.program_name, "buyer_username": row.buyer_username,
            "gross_usd": usd(row.gross_cents), "gateway_fee_usd": usd(row.fee_cents) if row.fee_cents is not None else None,
            "provider": row.provider, "original_currency": row.original_currency,
            "original_amount": row.original_amount, "valuation_kind": row.valuation_kind,
            "rate_snapshot": row.rate_snapshot,
            "owner_income_usd": usd(row.owner_cents), "platform_income_usd": usd(row.platform_cents),
            "status": row.status, "is_test": row.is_test}


def payout_json(row: PayoutRequest) -> dict:
    return {"id": row.id, "created_at": row.created_at.isoformat(), "amount_usd": usd(row.amount_cents),
            "status": row.status, "is_test": row.is_test, "owner_id": row.owner_id,
            "recipient_telegram_id": row.recipient_telegram_id,
            "provider": "mock" if row.is_test else "crypto_pay",
            "original_currency": "USD" if row.is_test else "USDT",
            "original_amount": usd(row.amount_cents) if row.is_test else row.asset_amount,
            "valuation_kind": "test" if row.is_test else "actual_usd", "rate_snapshot": row.rate_snapshot}


async def balance(session: AsyncSession, owner_id: int, is_test: bool = True) -> dict:
    values = (await session.execute(select(LedgerEntry.kind, func.sum(LedgerEntry.amount_cents))
                                   .where(LedgerEntry.owner_id == owner_id, LedgerEntry.is_test.is_(is_test))
                                   .group_by(LedgerEntry.kind))).all()
    kinds = {kind: int(amount) for kind, amount in values}
    stars = await session.scalar(select(func.coalesce(func.sum(LedgerEntry.amount_cents), 0)).where(
        LedgerEntry.owner_id == owner_id, LedgerEntry.is_test.is_(is_test),
        LedgerEntry.valuation_kind == "stars_estimate"))
    # Approved policy: Gramly advances liquidity against the Stars accounting estimate.
    return {"available_usd": usd(sum(kinds.values())),
            "reserved_usd": usd(-kinds.get("reserve", 0) - kinds.get("reserve_release", 0)),
            "stars_equivalent_usd": usd(int(stars or 0))}


async def create_mock_sale(session: AsyncSession, *, bot_id: int, buyer_telegram_id: int,
                           buyer_username: str, gross_usd: str | Decimal, gateway_fee_usd: str | Decimal,
                           started_at: datetime | None, paid_at: datetime | None) -> dict:
    bot = await session.scalar(select(ManagedBot).where(ManagedBot.id == bot_id).with_for_update())
    if not bot or bot.status != "active":
        raise HTTPException(409, "Тестовая продажа доступна для работающего бота")
    program = await session.get(Program, bot.program_id)
    gross, fee = cents(gross_usd), cents(gateway_fee_usd)
    owner, platform = split_sale(gross, fee, program.owner_share_bps)
    paid_at = paid_at or datetime.now(UTC)
    started_at = started_at or paid_at
    if paid_at.tzinfo is None or started_at.tzinfo is None or started_at > paid_at:
        raise HTTPException(422, "Некорректные даты тестового запуска и оплаты")
    reference = "mock:" + str(uuid4())
    session.add(StartEvent(bot_id=bot.id, telegram_user_id=buyer_telegram_id,
                           update_id=reference, occurred_at=started_at, is_test=True))
    row = Sale(provider_reference=reference, owner_id=bot.owner_id, bot_id=bot.id,
               program_id=program.id, program_name=program.name, owner_share_bps=program.owner_share_bps,
               buyer_telegram_id=buyer_telegram_id, buyer_username=buyer_username,
               gross_cents=gross, fee_cents=fee, owner_cents=owner, platform_cents=platform,
               status="confirmed", is_test=True, created_at=paid_at)
    session.add(row)
    await session.flush()
    session.add(LedgerEntry(owner_id=bot.owner_id, sale_id=row.id, kind="commission", amount_cents=owner))
    return sale_json(row, bot)


async def request_payout(session: AsyncSession, owner_id: int, amount: Decimal | str,
                         is_test: bool = True) -> dict:
    owner = await session.scalar(select(Owner).where(Owner.id == owner_id).with_for_update())
    if not owner:
        raise HTTPException(404, "Владелец не найден")
    amount_cents = cents(amount)
    current = await balance(session, owner_id, is_test)
    if not is_test and amount_cents < 1000:
        raise HTTPException(422, "Минимальная выплата — 10 USD")
    if amount_cents <= 0 or amount_cents > cents(current["available_usd"]):
        raise HTTPException(409, "Недостаточно доступных средств выбранного режима")
    row = PayoutRequest(owner_id=owner_id, amount_cents=amount_cents, is_test=is_test,
                        recipient_telegram_id=owner.telegram_id, spend_id="partners-" + uuid4().hex)
    session.add(row)
    await session.flush()
    session.add(LedgerEntry(owner_id=owner_id, payout_id=row.id, kind="reserve", amount_cents=-amount_cents,
                            is_test=is_test, valuation_kind="test" if is_test else "actual_usd"))
    return payout_json(row)


async def settle_payout(session: AsyncSession, payout_id: int, approve: bool) -> dict:
    initial = await session.get(PayoutRequest, payout_id)
    if not initial:
        raise HTTPException(404, "Заявка не найдена")
    await session.scalar(select(Owner).where(Owner.id == initial.owner_id).with_for_update())
    row = await session.scalar(select(PayoutRequest).where(PayoutRequest.id == payout_id)
                               .with_for_update().execution_options(populate_existing=True))
    target = ("paid" if row.is_test else "approved") if approve else "rejected"
    if row.status in {"paid", "rejected"}:
        if row.status != target:
            raise HTTPException(409, "Заявка уже завершена")
        return payout_json(row)
    if not row.is_test:
        if row.status in {"processing", "unknown"}:
            raise HTTPException(409, "Выплата сверяется с провайдером; резерв пока нельзя освободить")
        if approve:
            if not row.recipient_telegram_id or row.recipient_telegram_id < 1:
                raise HTTPException(409, "Получатель выплаты не подтверждён")
            row.status = "approved"
            return payout_json(row)
    row.status = target
    session.add(LedgerEntry(owner_id=row.owner_id, payout_id=row.id, kind="reserve_release",
                           amount_cents=row.amount_cents, is_test=row.is_test,
                           valuation_kind="test" if row.is_test else "actual_usd"))
    if approve:
        session.add(LedgerEntry(owner_id=row.owner_id, payout_id=row.id, kind="payout",
                               amount_cents=-row.amount_cents))
    return payout_json(row)


def period_bounds(date_from: date | None, date_to: date | None) -> tuple[date, date, datetime, datetime]:
    today = datetime.now(MOSCOW).date()
    start = date_from or today.replace(day=1)
    end = date_to or today
    if end < start or (end - start).days > 1096 or end.year >= 9999:
        raise HTTPException(422, "Выберите период не более трёх лет")
    return (start, end, datetime.combine(start, time.min, MOSCOW).astimezone(UTC),
            datetime.combine(end + timedelta(days=1), time.min, MOSCOW).astimezone(UTC))


async def totals(session: AsyncSession, bot_ids: list[int] | Select, start: datetime, end: datetime,
                 is_test: bool = True) -> dict:
    amounts = (await session.execute(select(func.count(Sale.id), func.coalesce(func.sum(Sale.gross_cents), 0),
                                           func.coalesce(func.sum(Sale.owner_cents), 0),
                                           func.coalesce(func.sum(Sale.owner_cents).filter(Sale.valuation_kind == "stars_estimate"), 0))
                                    .where(Sale.bot_id.in_(bot_ids), Sale.created_at >= start,
                                           Sale.created_at < end, Sale.status == "confirmed", Sale.is_test.is_(is_test))))
    count, sales, income, stars = amounts.one()
    cohort = select(StartEvent.bot_id, StartEvent.telegram_user_id, StartEvent.instance_id).where(
        StartEvent.bot_id.in_(bot_ids), StartEvent.occurred_at >= start, StartEvent.occurred_at < end,
        StartEvent.is_test.is_(is_test)).distinct().subquery()
    people = select(cohort.c.bot_id, cohort.c.telegram_user_id).distinct().subquery()
    started = int(await session.scalar(select(func.count()).select_from(people)) or 0)
    buyers_query = select(cohort.c.bot_id, cohort.c.telegram_user_id).join(
        Sale, (Sale.bot_id == cohort.c.bot_id) & (Sale.buyer_telegram_id == cohort.c.telegram_user_id)
        & Sale.instance_id.is_not_distinct_from(cohort.c.instance_id)).where(
        Sale.created_at >= start, Sale.created_at < end, Sale.status == "confirmed", Sale.is_test.is_(is_test)
    ).distinct().subquery()
    buyers = int(await session.scalar(select(func.count()).select_from(buyers_query)) or 0)
    conversion = (f"{Decimal(buyers) * 100 / Decimal(started):.2f}" if started else None)
    return {"sales_count": count, "sales_usd": usd(sales), "owner_income_usd": usd(income),
            "conversion_percent": conversion, "started_users": started, "buyers": buyers,
            "stars_equivalent_usd": usd(stars)}


def bucket_start(value: date, group: str) -> date:
    if group == "week":
        return value - timedelta(days=value.weekday())
    if group == "month":
        return value.replace(day=1)
    if group == "quarter":
        return value.replace(month=((value.month - 1) // 3) * 3 + 1, day=1)
    return value


def next_bucket(value: date, group: str) -> date:
    if group in {"day", "week"}:
        return value + timedelta(days=1 if group == "day" else 7)
    month = value.month + (1 if group == "month" else 3)
    return date(value.year + (month - 1) // 12, (month - 1) % 12 + 1, 1)


async def dashboard(session: AsyncSession, owner_id: int, bot_id: int | None, date_from: date | None,
                    date_to: date | None, group: str, is_test: bool = True) -> dict:
    from .maintenance import cached_report

    if group not in {"day", "week", "month", "quarter"}:
        raise HTTPException(422, "Выберите масштаб графика")
    first, last, start, end = period_bounds(date_from, date_to)
    # Bound chart work to 120 buckets; long periods require coarser grouping, not unbounded SQL.
    buckets = []
    current = bucket_start(first, group)
    while current <= last:
        following = next_bucket(current, group)
        buckets.append((current, following))
        current = following
        if len(buckets) > 120:
            raise HTTPException(422, "Для длинного периода выберите более крупный масштаб графика")
    if bot_id is not None:
        await owner_bot(session, owner_id, bot_id)

    async def collect() -> dict:
        bot_ids = select(ManagedBot.id).where(
            ManagedBot.owner_id == owner_id, *([ManagedBot.id == bot_id] if bot_id is not None else []))
        bots_count = await session.scalar(select(func.count()).select_from(bot_ids.subquery()))
        today = datetime.now(MOSCOW).date()
        _, _, today_start, today_end = period_bounds(today, today)
        summary = await totals(session, bot_ids, start, end, is_test)
        daily = await totals(session, bot_ids, today_start, today_end, is_test)
        sale_bucket = func.date_trunc(group, func.timezone("Europe/Moscow", Sale.created_at))
        amounts = (await session.execute(select(sale_bucket, func.sum(Sale.gross_cents), func.sum(Sale.owner_cents))
            .where(Sale.bot_id.in_(bot_ids), Sale.created_at >= start, Sale.created_at < end,
                   Sale.status == "confirmed", Sale.is_test.is_(is_test)).group_by(sale_bucket))).all()
        amount_map = {row[0].date(): (row[1], row[2]) for row in amounts}
        start_bucket = func.date_trunc(group, func.timezone("Europe/Moscow", StartEvent.occurred_at)).label("bucket")
        cohort = select(start_bucket, StartEvent.bot_id, StartEvent.telegram_user_id, StartEvent.instance_id).where(
            StartEvent.bot_id.in_(bot_ids), StartEvent.occurred_at >= start, StartEvent.occurred_at < end,
            StartEvent.is_test.is_(is_test)).distinct().cte("cohort")
        people = select(cohort.c.bucket, cohort.c.bot_id, cohort.c.telegram_user_id).distinct().subquery()
        counts = (await session.execute(select(people.c.bucket, func.count()).group_by(people.c.bucket))).all()
        count_map = {row[0].date(): row[1] for row in counts}
        buyers = select(cohort.c.bucket, cohort.c.bot_id, cohort.c.telegram_user_id).join(
            Sale, (Sale.bot_id == cohort.c.bot_id) & (Sale.buyer_telegram_id == cohort.c.telegram_user_id)
            & (sale_bucket == cohort.c.bucket) & Sale.instance_id.is_not_distinct_from(cohort.c.instance_id)).where(Sale.created_at >= start, Sale.created_at < end,
                Sale.status == "confirmed", Sale.is_test.is_(is_test)).distinct().cte("buyers")
        counts = (await session.execute(select(buyers.c.bucket, func.count()).group_by(buyers.c.bucket))).all()
        buyer_map = {row[0].date(): row[1] for row in counts}
        series = []
        for left, _ in buckets:
            sales, income = amount_map.get(left, (0, 0))
            started = count_map.get(left, 0)
            conversion = f"{Decimal(buyer_map.get(left, 0)) * 100 / started:.2f}" if started else None
            series.append({"date": left.isoformat(), "sales_usd": usd(sales),
                           "owner_income_usd": usd(income), "conversion_percent": conversion})
        return {"is_test": is_test, "currency": "USD", "period": {"date_from": first.isoformat(),
                "date_to": last.isoformat(), "timezone": "Europe/Moscow"}, "today": daily, "totals": summary,
                "series": series, "bots_count": bots_count}

    parameters = {"bot_id": bot_id, "date_from": first.isoformat(), "date_to": last.isoformat(),
                  "group": group, "today": datetime.now(MOSCOW).date().isoformat()}
    result = await cached_report(session, f"dashboard:{owner_id}:{is_test}", parameters, collect)
    await session.execute(text("SET LOCAL statement_timeout = '2s'"))
    return {**result, "balance": await balance(session, owner_id, is_test)}
