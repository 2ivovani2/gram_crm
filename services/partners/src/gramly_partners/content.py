"""Durable content allocation. Helpers join their caller's transaction; only tick commits."""
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import case, exists, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .content_models import (
    AllocationTrigger,
    BundleAssignment,
    ContentCalendar,
    ContentCycle,
    ContentEvent,
    ContentNotification,
    InstanceStateHistory,
)
from .models import CatalogItem, ManagedBot, ProgramAssignment, utcnow

MOSCOW = ZoneInfo("Europe/Moscow")
STATES = {"connecting", "active", "paused", "error", "detaching", "detached"}
ALLOCATION_BATCH = 15
CALENDAR_BATCH = 25


def moment(at: datetime | None = None) -> datetime:
    value = at or utcnow()
    if value.tzinfo is None:
        raise ValueError("Content timestamps must include a timezone")
    return value.astimezone(UTC)


def next_boundary(at: datetime) -> datetime:
    local = at.astimezone(MOSCOW)
    year, month = (local.year + 1, 1) if local.month == 12 else (local.year, local.month + 1)
    return datetime(year, month, 1, tzinfo=MOSCOW).astimezone(UTC)


async def event(session: AsyncSession, key: str, kind: str, *, instance_id: int | None = None,
                bundle_id: int | None = None, details: dict | None = None) -> None:
    await session.execute(insert(ContentEvent).values(
        event_key=key, kind=kind, instance_id=instance_id, bundle_id=bundle_id,
        details=details or {}, created_at=utcnow(),
    ).on_conflict_do_nothing(index_elements=[ContentEvent.event_key]))


async def notify(session: AsyncSession, key: str, kind: str, message: str, details: dict) -> None:
    await session.execute(insert(ContentNotification).values(
        event_key=key, kind=kind, message=message, details=details, created_at=utcnow(),
    ).on_conflict_do_nothing(index_elements=[ContentNotification.event_key]))


async def trigger_allocation(session: AsyncSession, program_id: int) -> None:
    now = utcnow()
    await session.execute(insert(AllocationTrigger).values(
        program_id=program_id, generation=1, processed_generation=0, due_at=now, updated_at=now,
    ).on_conflict_do_update(index_elements=[AllocationTrigger.program_id], set_={
        "generation": AllocationTrigger.generation + 1, "due_at": now, "updated_at": now,
    }))


async def current_instance(session: AsyncSession, bot_id: int) -> ProgramAssignment | None:
    return await session.scalar(select(ProgramAssignment).where(
        ProgramAssignment.bot_id == bot_id, ProgramAssignment.ended_at.is_(None)))


async def record_state(session: AsyncSession, bot: ManagedBot, state: str,
                       at: datetime | None = None) -> None:
    if state not in STATES:
        raise ValueError("Invalid instance state")
    now = moment(at)
    await session.flush()
    instance = await current_instance(session, bot.id)
    if not instance:
        return
    inserted = await session.scalar(insert(InstanceStateHistory).values(
        instance_id=instance.id, bot_revision=bot.revision, state=state, occurred_at=now,
    ).on_conflict_do_nothing(index_elements=[InstanceStateHistory.instance_id,
                                           InstanceStateHistory.bot_revision, InstanceStateHistory.state])
      .returning(InstanceStateHistory.id))
    if inserted and state == "active":
        await trigger_allocation(session, instance.program_id)


async def open_cycle(session: AsyncSession, instance: ProgramAssignment, key: str,
                     boundary: datetime, eligible: bool = True) -> int | None:
    cycle_id = await session.scalar(insert(ContentCycle).values(
        instance_id=instance.id, cycle_key=key, boundary_at=boundary,
        target=15 if eligible else 0, assigned=0, status="pending" if eligible else "skipped",
        created_at=utcnow(),
    ).on_conflict_do_nothing(index_elements=[ContentCycle.instance_id, ContentCycle.cycle_key])
      .returning(ContentCycle.id))
    if cycle_id:
        await event(session, f"cycle:{cycle_id}", "cycle_opened" if eligible else "cycle_skipped",
                    instance_id=instance.id, details={"cycle_id": cycle_id, "cycle_key": key,
                                                       "target": 15 if eligible else 0})
    return cycle_id


async def activate(session: AsyncSession, bot: ManagedBot, at: datetime | None = None) -> None:
    now = moment(at)
    await session.flush()
    await session.refresh(bot, with_for_update=True)
    instance = await current_instance(session, bot.id)
    if not instance or bot.status != "active":
        return
    await record_state(session, bot, "active", now)
    if await open_cycle(session, instance, "activation", now):
        await trigger_allocation(session, instance.program_id)


async def release_instance(session: AsyncSession, instance_id: int, at: datetime | None = None) -> None:
    now = moment(at)
    instance = await session.get(ProgramAssignment, instance_id)
    if not instance:
        return
    # Bot-first order agrees with API mutations; allocator skips a currently edited bot.
    bot = await session.scalar(select(ManagedBot).where(ManagedBot.id == instance.bot_id).with_for_update())
    await session.refresh(instance, with_for_update=True)
    if instance.ended_at is not None and await session.scalar(select(ContentEvent.id).where(
            ContentEvent.event_key == f"released:{instance_id}")):
        return
    if instance.ended_at is None:
        instance.ended_at = now
    await session.execute(update(BundleAssignment).where(
        BundleAssignment.instance_id == instance_id, BundleAssignment.revoked_at.is_(None),
    ).values(revoked_at=now, revoked_reason="instance_end"))
    await session.execute(update(ContentCycle).where(
        ContentCycle.instance_id == instance_id, ContentCycle.status == "pending",
    ).values(status="closed"))
    await session.execute(insert(InstanceStateHistory).values(
        instance_id=instance_id, bot_revision=bot.revision, state="detached", occurred_at=now,
    ).on_conflict_do_nothing(index_elements=[InstanceStateHistory.instance_id,
                                           InstanceStateHistory.bot_revision, InstanceStateHistory.state]))
    await event(session, f"released:{instance_id}", "instance_released", instance_id=instance_id)
    await trigger_allocation(session, instance.program_id)


async def invalidate_bundle(session: AsyncSession, item: CatalogItem) -> None:
    await session.flush()
    await session.refresh(item, with_for_update=True)
    version = item.publication_version
    await session.execute(update(BundleAssignment).where(
        BundleAssignment.bundle_id == item.id, BundleAssignment.publication_version == version,
        BundleAssignment.revoked_at.is_(None),
    ).values(revoked_at=utcnow(), revoked_reason="publication_end"))
    item.publication_version += 1
    await event(session, f"invalidated:{item.id}:{version}", "publication_invalidated", bundle_id=item.id,
                details={"publication_version": version})
    await trigger_allocation(session, item.program_id)


def current_assignment_conditions():
    return (BundleAssignment.revoked_at.is_(None), CatalogItem.state == "published",
            BundleAssignment.publication_version == CatalogItem.publication_version)


async def assigned_bundle(session: AsyncSession, instance_id: int, bundle_id: int) -> CatalogItem | None:
    return await session.scalar(select(CatalogItem).join(
        BundleAssignment, BundleAssignment.bundle_id == CatalogItem.id).join(
        ProgramAssignment, ProgramAssignment.id == BundleAssignment.instance_id).join(
        ManagedBot, ManagedBot.id == ProgramAssignment.bot_id).where(
            BundleAssignment.instance_id == instance_id, CatalogItem.id == bundle_id,
            ProgramAssignment.ended_at.is_(None), ManagedBot.status == "active",
            ManagedBot.program_id == ProgramAssignment.program_id,
            CatalogItem.program_id == ProgramAssignment.program_id, *current_assignment_conditions()))


async def instance_summary(session: AsyncSession, bot_id: int) -> dict:
    instance = await current_instance(session, bot_id)
    if not instance:
        return {"instance_id": None, "assigned_bundles": 0, "pending_bundles": 0, "next_cycle_at": None}
    assigned = await session.scalar(select(func.count(BundleAssignment.id)).join(
        CatalogItem, CatalogItem.id == BundleAssignment.bundle_id).where(
            BundleAssignment.instance_id == instance.id, *current_assignment_conditions()))
    pending = await session.scalar(select(func.coalesce(func.sum(ContentCycle.target - ContentCycle.assigned), 0))
                                   .where(ContentCycle.instance_id == instance.id, ContentCycle.status == "pending"))
    state = await session.scalar(select(ManagedBot.status).where(ManagedBot.id == bot_id))
    return {"instance_id": instance.id, "assigned_bundles": int(assigned or 0),
            "pending_bundles": int(pending or 0),
            "next_cycle_at": next_boundary(utcnow()).isoformat() if state == "active" else None}


async def calendar_step(session: AsyncSession, now: datetime) -> bool:
    calendar = await session.get(ContentCalendar, "monthly")
    if not calendar:
        # Start observing now, never synthesize historical eligibility before installation.
        await session.execute(insert(ContentCalendar).values(
            name="monthly", next_boundary_at=next_boundary(now), last_instance_id=0, started_at=now,
        ).on_conflict_do_nothing(index_elements=[ContentCalendar.name]))
        return True
    if calendar.next_boundary_at > now:
        return False
    calendar = await session.scalar(select(ContentCalendar).where(
        ContentCalendar.name == "monthly", ContentCalendar.next_boundary_at <= now,
    ).with_for_update(skip_locked=True))
    if not calendar:
        return False
    boundary = calendar.next_boundary_at
    asof_state = select(InstanceStateHistory.state).where(
        InstanceStateHistory.instance_id == ProgramAssignment.id,
        InstanceStateHistory.occurred_at <= boundary,
    ).order_by(InstanceStateHistory.occurred_at.desc(), InstanceStateHistory.id.desc()).limit(1).scalar_subquery()
    rows = (await session.execute(select(ProgramAssignment, asof_state).where(
        ProgramAssignment.id > calendar.last_instance_id, ProgramAssignment.started_at <= boundary,
        or_(ProgramAssignment.ended_at.is_(None), ProgramAssignment.ended_at > boundary),
    ).order_by(ProgramAssignment.id).limit(CALENDAR_BATCH))).all()
    programs = set()
    key = boundary.astimezone(MOSCOW).strftime("%Y-%m")
    for instance, state in rows:
        if state is None:
            await event(session, f"unknown:{instance.id}:{key}", "cycle_eligibility_unknown",
                        instance_id=instance.id, details={"cycle_key": key})
        else:
            cycle_id = await open_cycle(session, instance, key, boundary, state == "active")
            if cycle_id and state == "active":
                if instance.ended_at is not None:
                    await session.execute(update(ContentCycle).where(ContentCycle.id == cycle_id).values(status="closed"))
                else:
                    programs.add(instance.program_id)
        calendar.last_instance_id = instance.id
    for program_id in programs:
        await trigger_allocation(session, program_id)
    if len(rows) < CALENDAR_BATCH:
        calendar.next_boundary_at = next_boundary(boundary)
        calendar.last_instance_id = 0
    return True


def eligible_instance_query(program_id: int):
    pending = exists(select(ContentCycle.id).where(
        ContentCycle.instance_id == ProgramAssignment.id, ContentCycle.status == "pending",
        ContentCycle.assigned < ContentCycle.target))
    never_owned = ~exists(select(BundleAssignment.id).where(
        BundleAssignment.instance_id == ProgramAssignment.id, BundleAssignment.bundle_id == CatalogItem.id)
        .correlate(ProgramAssignment, CatalogItem))
    available = exists(select(CatalogItem.id).where(
        CatalogItem.program_id == program_id, CatalogItem.state == "published", never_owned))
    return select(ProgramAssignment).join(ManagedBot, ManagedBot.id == ProgramAssignment.bot_id).where(
        ProgramAssignment.program_id == program_id, ProgramAssignment.ended_at.is_(None),
        ManagedBot.status == "active", ManagedBot.program_id == ProgramAssignment.program_id, pending, available)


async def notice_deficits(session: AsyncSession, program_id: int) -> bool:
    already_notified = exists(select(ContentNotification.id).where(
        ContentNotification.event_key == func.concat("deficit:", ContentCycle.id, ":", ContentCycle.assigned))
        .correlate(ContentCycle))
    query = select(ContentCycle, ManagedBot).join(
        ProgramAssignment, ProgramAssignment.id == ContentCycle.instance_id).join(
        ManagedBot, ManagedBot.id == ProgramAssignment.bot_id).where(
            ProgramAssignment.program_id == program_id, ProgramAssignment.ended_at.is_(None),
            ContentCycle.status == "pending", ManagedBot.status == "active", ~already_notified,
    ).order_by(ContentCycle.id)
    rows = (await session.execute(query.limit(CALENDAR_BATCH))).all()
    for cycle, bot in rows:
        deficit = cycle.target - cycle.assigned
        await notify(session, f"deficit:{cycle.id}:{cycle.assigned}", "content_deficit",
                     f"Для «{bot.title}» не хватает {deficit} комплектов до пакета из {cycle.target}.",
                     {"instance_id": cycle.instance_id, "bot_id": bot.id, "cycle_key": cycle.cycle_key,
                      "deficit": deficit, "recommended_new": deficit})
    return bool(await session.scalar(query.exists().select()))


async def allocate_step(session: AsyncSession, program_id: int, now: datetime) -> bool:
    trigger = await session.get(AllocationTrigger, program_id)
    observed = trigger.generation
    held = (select(BundleAssignment.instance_id, func.count(BundleAssignment.id).label("held")).join(
        CatalogItem, CatalogItem.id == BundleAssignment.bundle_id).where(
            *current_assignment_conditions(), CatalogItem.program_id == program_id)
        .group_by(BundleAssignment.instance_id).subquery())
    uses = (select(BundleAssignment.bundle_id, func.count(BundleAssignment.id).label("uses")).join(
        CatalogItem, CatalogItem.id == BundleAssignment.bundle_id).where(
            *current_assignment_conditions(), CatalogItem.program_id == program_id)
        .group_by(BundleAssignment.bundle_id).subquery())
    retained = exists(select(BundleAssignment.id).where(
        BundleAssignment.bundle_id == CatalogItem.id, BundleAssignment.revoked_at.is_(None),
        BundleAssignment.publication_version == CatalogItem.publication_version).correlate(CatalogItem))
    owned = exists(select(BundleAssignment.id).where(
        BundleAssignment.instance_id == ProgramAssignment.id, BundleAssignment.bundle_id == CatalogItem.id)
        .correlate(ProgramAssignment, CatalogItem))
    free_for_instance = exists(select(CatalogItem.id).where(
        CatalogItem.program_id == program_id, CatalogItem.state == "published", ~retained, ~owned)
        .correlate(ProgramAssignment))
    blocked = False
    for _ in range(ALLOCATION_BATCH):
        instance = await session.scalar(eligible_instance_query(program_id).outerjoin(
            held, held.c.instance_id == ProgramAssignment.id).order_by(
                case((free_for_instance, 0), else_=1), func.coalesce(held.c.held, 0), func.random())
            .limit(1).with_for_update(of=ManagedBot, skip_locked=True))
        if not instance:
            break
        cycle = await session.scalar(select(ContentCycle).where(
            ContentCycle.instance_id == instance.id, ContentCycle.status == "pending",
        ).order_by(ContentCycle.boundary_at, ContentCycle.id).limit(1).with_for_update())
        candidate = (await session.execute(select(CatalogItem, func.coalesce(uses.c.uses, 0)).outerjoin(
            uses, uses.c.bundle_id == CatalogItem.id).where(
                CatalogItem.program_id == program_id, CatalogItem.state == "published",
                ~exists(select(BundleAssignment.id).where(BundleAssignment.instance_id == instance.id,
                                                          BundleAssignment.bundle_id == CatalogItem.id)),
        ).order_by(func.coalesce(uses.c.uses, 0), func.random()).limit(1)
          .with_for_update(read=True, key_share=True, of=CatalogItem, skip_locked=True))).first()
        if candidate is None:
            blocked = True
            break
        item, use_count = candidate
        bot = await session.get(ManagedBot, instance.bot_id)
        debt = await session.scalar(select(func.coalesce(func.sum(ContentCycle.target - ContentCycle.assigned), 0))
                                   .join(ProgramAssignment, ProgramAssignment.id == ContentCycle.instance_id)
                                   .join(ManagedBot, ManagedBot.id == ProgramAssignment.bot_id).where(
                                       ProgramAssignment.program_id == program_id,
                                       ProgramAssignment.ended_at.is_(None), ManagedBot.status == "active",
                                       ContentCycle.status == "pending"))
        assignment = BundleAssignment(instance_id=instance.id, bundle_id=item.id, cycle_id=cycle.id,
                                      publication_version=item.publication_version, assigned_at=now)
        session.add(assignment)
        cycle.assigned += 1
        if cycle.assigned == cycle.target:
            cycle.status = "complete"
        await session.flush()
        await event(session, f"assignment:{assignment.id}", "bundle_assigned", instance_id=instance.id,
                    bundle_id=item.id, details={"assignment_id": assignment.id, "cycle_id": cycle.id,
                                               "publication_version": item.publication_version,
                                               "forced_repeat": bool(use_count)})
        if cycle.status == "complete":
            await event(session, f"cycle_complete:{cycle.id}", "cycle_completed", instance_id=instance.id,
                        details={"cycle_id": cycle.id, "assigned": cycle.assigned, "target": cycle.target})
        if use_count:
            others = (await session.execute(select(ManagedBot.id, ManagedBot.title).join(
                ProgramAssignment, ProgramAssignment.bot_id == ManagedBot.id).join(
                BundleAssignment, BundleAssignment.instance_id == ProgramAssignment.id).where(
                    BundleAssignment.bundle_id == item.id, BundleAssignment.revoked_at.is_(None),
                    BundleAssignment.publication_version == item.publication_version,
                    ProgramAssignment.id != instance.id,
            ).order_by(ManagedBot.id).limit(25))).all()
            await notify(session, f"repeat:{assignment.id}", "forced_repeat",
                         f"Комплект «{item.title}» повторно назначен боту «{bot.title}».",
                         {"bundle_id": item.id, "bundle_title": item.title, "bot_id": bot.id,
                          "bot_title": bot.title, "instance_id": instance.id, "uses": int(use_count) + 1,
                          "other_bots": [{"id": i, "title": title} for i, title in others],
                          "other_bots_count": int(use_count), "deficit": cycle.target - cycle.assigned,
                          "recommended_new": max(1, int(debt))})
    more = await session.scalar(eligible_instance_query(program_id).exists().select())
    values = {"updated_at": now, "due_at": now + timedelta(seconds=1) if blocked or more else now}
    if not more:
        if await notice_deficits(session, program_id):
            values["due_at"] = now + timedelta(seconds=1)
        else:
            values["processed_generation"] = observed
    await session.execute(update(AllocationTrigger).where(AllocationTrigger.program_id == program_id).values(**values))
    return True


async def tick(sessions: async_sessionmaker[AsyncSession]) -> bool:
    """One bounded step. Caller is responsible for Hello-pressure gating."""
    async with sessions() as session, session.begin():
        await session.execute(text("SET LOCAL statement_timeout = '2000'"))
        now = utcnow()
        if await calendar_step(session, now):
            return True
        programs = (await session.scalars(select(AllocationTrigger.program_id).where(
            AllocationTrigger.generation > AllocationTrigger.processed_generation,
            AllocationTrigger.due_at <= now,
        ).order_by(AllocationTrigger.updated_at, AllocationTrigger.program_id).limit(4))).all()
        for program_id in programs:
            locked = await session.scalar(text("SELECT pg_try_advisory_xact_lock(:scope, :program)"),
                                          {"scope": 4674128, "program": program_id})
            if locked:
                trigger = await session.get(AllocationTrigger, program_id)
                if trigger.generation > trigger.processed_generation and trigger.due_at <= now:
                    return await allocate_step(session, program_id, now)
        return False
