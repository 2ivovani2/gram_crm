"""Content tests use a dedicated disposable PostgreSQL database, never Hello or production."""
import asyncio
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gramly_partners import content
from gramly_partners.content_models import (
    AllocationTrigger,
    BundleAssignment,
    BundleMedia,
    ContentCalendar,
    ContentCycle,
    ContentEvent,
    ContentNotification,
    InstanceStateHistory,
)
from gramly_partners.models import Base, CatalogItem, ManagedBot, Media, Owner, Program, ProgramAssignment

NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
BOUNDARY = datetime(2026, 11, 30, 21, tzinfo=UTC)  # Dec1 00:00 Moscow


@pytest_asyncio.fixture
async def content_db(monkeypatch):
    monkeypatch.setattr(content, "utcnow", lambda: NOW)
    url = os.environ.get("PARTNERS_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("Set PARTNERS_TEST_DATABASE_URL to the isolated content test database")
    if url.rsplit("/", 1)[-1].split("?")[0] != "gramly_partners_content_test":
        pytest.skip("Content destructive fixture requires gramly_partners_content_test")
    engine = create_async_engine(url, pool_size=4, max_overflow=0)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add_all([Owner(id=1, telegram_id=111), Program(id=1, slug="circles", name="Кружки")])
    yield sessions
    await engine.dispose()


async def add_bot(session, number, *, at=NOW, active=True, history=True):
    bot = ManagedBot(owner_id=1, telegram_id=10000 + number, title=f"Bot{number}", program_id=1,
                     status="active" if active else "connecting", revision=1)
    session.add(bot)
    await session.flush()
    instance = ProgramAssignment(bot_id=bot.id, program_id=1, started_at=at)
    session.add(instance)
    await session.flush()
    if active and history:
        await content.activate(session, bot, at)
    return bot, instance


async def add_catalog(session, count, offset=0, state="published"):
    items = []
    for number in range(offset, offset + count):
        media_id = f"00000000-0000-0000-0000-{number:012d}"
        session.add(Media(id=media_id, storage_key=f"synthetic/{number}", size_bytes=100, uploaded_by="test"))
        await session.flush()
        item = CatalogItem(program_id=1, title=f"Bundle{number}", media_id=media_id, state=state)
        session.add(item)
        await session.flush()
        session.add(BundleMedia(catalog_item_id=item.id, media_id=media_id, position=0))
        items.append(item)
    return items


async def drain(sessions, at=NOW):
    for number in range(120):
        with patch.object(content, "utcnow", return_value=at + timedelta(seconds=(number + 1) * 2)):
            if not await content.tick(sessions):
                return number
    pytest.fail("Content tick never became idle")


async def count(sessions, model):
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(model))


@pytest.mark.asyncio
async def test_partial15_zero_deficit_waits_for_publication_without_polling(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        bot, instance = await add_bot(session, 1)
    await drain(sessions)
    async with sessions() as session:
        summary = await content.instance_summary(session, bot.id)
        assert summary["assigned_bundles"] == 0 and summary["pending_bundles"] == 15
        assert await content.assigned_bundle(session, instance.id, 123) is None
        trigger = await session.get(AllocationTrigger, 1)
        assert trigger.generation == trigger.processed_generation
    assert await drain(sessions) == 0
    async with sessions() as session, session.begin():
        await add_catalog(session, 3)
        await content.trigger_allocation(session, 1)
    await drain(sessions)
    async with sessions() as session:
        summary = await content.instance_summary(session, bot.id)
        assert summary["assigned_bundles"] == 3 and summary["pending_bundles"] == 12
        cycle = await session.scalar(select(ContentCycle))
        assert cycle.target == 15 and cycle.assigned == 3 and cycle.status == "pending"
        assert await session.scalar(select(func.count(ContentNotification.id))) == 2
    async with sessions() as session, session.begin():
        await add_catalog(session, 12, offset=3)
        await content.trigger_allocation(session, 1)
    await drain(sessions)
    async with sessions() as session:
        summary = await content.instance_summary(session, bot.id)
        assert summary["assigned_bundles"] == 15 and summary["pending_bundles"] == 0
        assert (await session.scalar(select(ContentCycle))).status == "complete"
    assert await drain(sessions) == 0


@pytest.mark.asyncio
async def test_activation_and_state_history_are_idempotent(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        bot, _ = await add_bot(session, 1)
        before = (await session.get(AllocationTrigger, 1)).generation
        await content.activate(session, bot, NOW + timedelta(hours=1))
        await session.refresh(await session.get(AllocationTrigger, 1))
        after = (await session.get(AllocationTrigger, 1)).generation
        assert before == after
    assert await count(sessions, ContentCycle) == 1
    assert await count(sessions, InstanceStateHistory) == 1


@pytest.mark.asyncio
async def test_fairness_global_free_first_minimum_uses_and_repeat_notifications(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        await add_catalog(session, 20)
        bots = [await add_bot(session, i) for i in range(3)]
    with patch.object(content, "utcnow", return_value=NOW):
        assert await content.tick(sessions)  # Initialize durable calendar.
        assert await content.tick(sessions)  # One bounded allocation batch15.
    async with sessions() as session:
        held = (await session.execute(select(BundleAssignment.instance_id, func.count(BundleAssignment.id))
                                      .group_by(BundleAssignment.instance_id))).all()
        assert sorted(n for _, n in held) == [5, 5, 5]
    await drain(sessions)
    async with sessions() as session:
        assignments = (await session.scalars(select(BundleAssignment).order_by(BundleAssignment.id))).all()
        assert len(assignments) == 45
        assert len({a.bundle_id for a in assignments[:20]}) == 20
        for _, instance in bots:
            own = [a.bundle_id for a in assignments if a.instance_id == instance.id]
            assert len(own) == len(set(own)) == 15
        # Verify the greedy minimum at each decision, not an accidental final RNG distribution.
        uses = {bundle_id: 0 for bundle_id in {a.bundle_id for a in assignments}}
        owned = {instance.id: set() for _, instance in bots}
        for assignment in assignments:
            allowed = set(uses) - owned[assignment.instance_id]
            assert uses[assignment.bundle_id] == min(uses[bundle_id] for bundle_id in allowed)
            uses[assignment.bundle_id] += 1
            owned[assignment.instance_id].add(assignment.bundle_id)
        notices = (await session.scalars(select(ContentNotification).where(
            ContentNotification.kind == "forced_repeat"))).all()
        assert len(notices) == 25
        assert all(n.details["uses"] >= 2 and n.details["other_bots"]
                   and n.details["recommended_new"] > 0 for n in notices)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["paused", "error"])
async def test_paused_and_error_hold_assignments_do_not_receive_and_resume_same_deficit(content_db, state):
    sessions = content_db
    async with sessions() as session, session.begin():
        await add_catalog(session, 3)
        bot, instance = await add_bot(session, 1)
    await drain(sessions)
    async with sessions() as session, session.begin():
        row = await session.get(ManagedBot, bot.id)
        row.status, row.revision = state, row.revision + 1
        await content.record_state(session, row, state, NOW + timedelta(hours=1))
        await add_catalog(session, 12, offset=3)
        await content.trigger_allocation(session, 1)
    await drain(sessions)
    async with sessions() as session:
        summary = await content.instance_summary(session, bot.id)
        assert summary["assigned_bundles"] == 3 and summary["pending_bundles"] == 12
        assert summary["next_cycle_at"] is None
        assigned = await session.scalar(select(BundleAssignment).where(BundleAssignment.instance_id == instance.id))
        assert await content.assigned_bundle(session, instance.id, assigned.bundle_id) is None
    async with sessions() as session, session.begin():
        row = await session.get(ManagedBot, bot.id)
        row.status, row.revision = "active", row.revision + 1
        await content.activate(session, row, NOW + timedelta(hours=2))
    await drain(sessions)
    assert await count(sessions, ContentCycle) == 1
    assert await count(sessions, BundleAssignment) == 15


@pytest.mark.asyncio
async def test_archive_republish_never_revives_or_reissues_same_identity(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        item = (await add_catalog(session, 1))[0]
        bot, instance = await add_bot(session, 1)
    await drain(sessions)
    async with sessions() as session, session.begin():
        row = await session.get(CatalogItem, item.id)
        assert await content.assigned_bundle(session, instance.id, item.id)
        await content.invalidate_bundle(session, row)
        row.state = "archived"
    async with sessions() as session, session.begin():
        row = await session.get(CatalogItem, item.id)
        row.state = "published"
        await content.trigger_allocation(session, 1)
    await drain(sessions)
    async with sessions() as session:
        assert await content.assigned_bundle(session, instance.id, item.id) is None
        assignment = await session.scalar(select(BundleAssignment))
        assert assignment.revoked_at is not None and assignment.publication_version == 1
        assert (await session.get(CatalogItem, item.id)).publication_version == 2
        assert (await content.instance_summary(session, bot.id))["assigned_bundles"] == 0
    assert await count(sessions, BundleAssignment) == 1


@pytest.mark.asyncio
async def test_release_preserves_history_frees_uses_and_new_instance_can_receive_bundle(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        item = (await add_catalog(session, 1))[0]
        bot, instance = await add_bot(session, 1)
    await drain(sessions)
    async with sessions() as session, session.begin():
        await content.release_instance(session, instance.id, NOW + timedelta(hours=1))
        row = await session.get(ManagedBot, bot.id)
        new_instance = ProgramAssignment(bot_id=bot.id, program_id=1, started_at=NOW + timedelta(hours=2))
        session.add(new_instance)
        row.revision += 1
        await session.flush()
        await content.activate(session, row, NOW + timedelta(hours=2))
    await drain(sessions)
    async with sessions() as session:
        assert (await session.get(ProgramAssignment, instance.id)).ended_at is not None
        assert await content.assigned_bundle(session, instance.id, item.id) is None
        assert await content.assigned_bundle(session, new_instance.id, item.id)
        assert (await session.scalar(select(ContentCycle).where(ContentCycle.instance_id == instance.id))).status == "closed"
        assert await session.scalar(select(func.count(ContentNotification.id)).where(
            ContentNotification.kind == "forced_repeat")) == 0
    assert await count(sessions, BundleAssignment) == 2


@pytest.mark.asyncio
async def test_monthly_eligibility_is_durable_asof_boundary_not_current_state(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        active_then_paused, first = await add_bot(session, 1)
        paused_then_active, second = await add_bot(session, 2)
        paused_then_active.status, paused_then_active.revision = "paused", 2
        await content.record_state(session, paused_then_active, "paused", BOUNDARY - timedelta(seconds=1))
        active_then_paused.status, active_then_paused.revision = "paused", 2
        await content.record_state(session, active_then_paused, "paused", BOUNDARY + timedelta(seconds=1))
        paused_then_active.status, paused_then_active.revision = "active", 3
        await content.record_state(session, paused_then_active, "active", BOUNDARY + timedelta(seconds=2))
        session.add(ContentCalendar(name="monthly", next_boundary_at=BOUNDARY, last_instance_id=0, started_at=NOW))
    await drain(sessions, BOUNDARY + timedelta(days=2))
    async with sessions() as session:
        cycles = {c.instance_id: c for c in (await session.scalars(select(ContentCycle).where(
            ContentCycle.cycle_key == "2026-12"))).all()}
        assert cycles[first.id].status == "pending" and cycles[first.id].target == 15
        assert cycles[second.id].status == "skipped" and cycles[second.id].target == 0
        assert (await session.get(ContentCalendar, "monthly")).next_boundary_at == datetime(2026, 12, 31, 21, tzinfo=UTC)
    assert await count(sessions, ContentCycle) == 4
    assert await drain(sessions, BOUNDARY + timedelta(days=3)) == 0


@pytest.mark.asyncio
async def test_calendar_no_fake_history_and_no_monthly_for_instance_created_after_boundary(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        _, unknown = await add_bot(session, 1, history=False)
        _, late = await add_bot(session, 2, at=BOUNDARY + timedelta(seconds=1))
        session.add(ContentCalendar(name="monthly", next_boundary_at=BOUNDARY, last_instance_id=0, started_at=NOW))
    await drain(sessions, BOUNDARY + timedelta(days=1))
    async with sessions() as session:
        monthly = (await session.scalars(select(ContentCycle).where(ContentCycle.cycle_key == "2026-12"))).all()
        assert not monthly
        unknown_event = await session.scalar(select(ContentEvent).where(ContentEvent.kind == "cycle_eligibility_unknown"))
        assert unknown_event.instance_id == unknown.id
        assert await session.scalar(select(func.count(InstanceStateHistory.id)).where(
            InstanceStateHistory.instance_id == unknown.id)) == 0
        assert late.started_at > BOUNDARY


@pytest.mark.asyncio
async def test_rollback_does_not_lose_allocation_trigger_or_partial_results(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        await add_catalog(session, 20)
        await add_bot(session, 1)
    with patch.object(content, "utcnow", return_value=NOW):
        await content.tick(sessions)
        with patch.object(content, "event", side_effect=RuntimeError("synthetic failure")):
            with pytest.raises(RuntimeError, match="synthetic"):
                await content.tick(sessions)
    assert await count(sessions, BundleAssignment) == 0
    await drain(sessions)
    assert await count(sessions, BundleAssignment) == 15


@pytest.mark.asyncio
async def test_two_workers_do_not_duplicate_assignments_or_cycles(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        await add_catalog(session, 18)
        await add_bot(session, 1)
        await add_bot(session, 2)
        session.add(ContentCalendar(name="monthly", next_boundary_at=BOUNDARY, last_instance_id=0, started_at=NOW))
    with patch.object(content, "utcnow", return_value=NOW):
        await asyncio.gather(content.tick(sessions), content.tick(sessions))
    await drain(sessions)
    assert await count(sessions, BundleAssignment) == 30
    assert await count(sessions, ContentCycle) == 2
    async with sessions() as session:
        pairs = (await session.execute(select(BundleAssignment.instance_id, BundleAssignment.bundle_id))).all()
        assert len(pairs) == len(set(pairs))


@pytest.mark.asyncio
async def test_bot_locked_by_editor_does_not_lose_pending_trigger(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        await add_catalog(session, 15)
        bot, _ = await add_bot(session, 1)
        session.add(ContentCalendar(name="monthly", next_boundary_at=BOUNDARY, last_instance_id=0, started_at=NOW))
    async with sessions() as editor, editor.begin():
        await editor.scalar(select(ManagedBot).where(ManagedBot.id == bot.id).with_for_update())
        with patch.object(content, "utcnow", return_value=NOW):
            assert await content.tick(sessions)
        async with sessions() as session:
            trigger = await session.get(AllocationTrigger, 1)
            assert trigger.generation > trigger.processed_generation
            assert await session.scalar(select(func.count(BundleAssignment.id))) == 0
    await drain(sessions)
    assert await count(sessions, BundleAssignment) == 15


@pytest.mark.asyncio
async def test_monthly_cursor_survives_restart_between_batches(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        for i in range(27):
            await add_bot(session, i)
        session.add(ContentCalendar(name="monthly", next_boundary_at=BOUNDARY, last_instance_id=0, started_at=NOW))
    with patch.object(content, "utcnow", return_value=BOUNDARY + timedelta(days=1)):
        assert await content.tick(sessions)
    async with sessions() as session:
        calendar = await session.get(ContentCalendar, "monthly")
        assert calendar.next_boundary_at == BOUNDARY and calendar.last_instance_id == 25
        assert await session.scalar(select(func.count(ContentCycle.id)).where(
            ContentCycle.cycle_key == "2026-12")) == 25
    await drain(sessions, BOUNDARY + timedelta(days=1))
    async with sessions() as session:
        assert await session.scalar(select(func.count(ContentCycle.id)).where(
            ContentCycle.cycle_key == "2026-12")) == 27
        assert (await session.get(ContentCalendar, "monthly")).last_instance_id == 0
        # Deficit notifications are also bounded/durable; none of the last2 instances disappears.
        assert await session.scalar(select(func.count(ContentNotification.id)).where(
            ContentNotification.kind == "content_deficit")) == 54


@pytest.mark.asyncio
async def test_missed_paused_months_are_not_caught_up_after_resume(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        bot, _ = await add_bot(session, 1)
        bot.status, bot.revision = "paused", 2
        await content.record_state(session, bot, "paused", BOUNDARY - timedelta(hours=1))
        bot.status, bot.revision = "active", 3
        resumed_at = datetime(2027, 2, 5, tzinfo=UTC)
        await content.activate(session, bot, resumed_at)
        session.add(ContentCalendar(name="monthly", next_boundary_at=BOUNDARY, last_instance_id=0, started_at=NOW))
    await drain(sessions, resumed_at)
    async with sessions() as session:
        monthly = (await session.scalars(select(ContentCycle).where(ContentCycle.cycle_key != "activation"))).all()
        assert {c.cycle_key for c in monthly} == {"2026-12", "2027-01", "2027-02"}
        assert all(c.status == "skipped" and c.target == 0 for c in monthly)
        summary = await content.instance_summary(session, bot.id)
        assert summary["pending_bundles"] == 15  # Original activation deficit only.


@pytest.mark.asyncio
async def test_global_free_priority_survives_revoked_lifetime_ownership(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        items = await add_catalog(session, 2)
        first_bot, first = await add_bot(session, 1)
        _, second = await add_bot(session, 2)
        first_cycle = await session.scalar(select(ContentCycle).where(ContentCycle.instance_id == first.id))
        second_cycle = await session.scalar(select(ContentCycle).where(ContentCycle.instance_id == second.id))
        session.add_all([
            BundleAssignment(instance_id=first.id, bundle_id=items[0].id, cycle_id=first_cycle.id,
                             publication_version=1, assigned_at=NOW, revoked_at=NOW),
            BundleAssignment(instance_id=second.id, bundle_id=items[1].id, cycle_id=second_cycle.id,
                             publication_version=1, assigned_at=NOW),
        ])
        first_cycle.assigned = second_cycle.assigned = 1
        session.add(ContentCalendar(name="monthly", next_boundary_at=BOUNDARY, last_instance_id=0, started_at=NOW))
    await drain(sessions)
    async with sessions() as session:
        events = (await session.scalars(select(ContentEvent).where(ContentEvent.kind == "bundle_assigned")
                                        .order_by(ContentEvent.id))).all()
        assert events[0].instance_id == second.id and events[0].bundle_id == items[0].id
        assert not events[0].details["forced_repeat"]
        assert events[1].instance_id == first.id and events[1].details["forced_repeat"]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["paused", "error"])
async def test_retained_paused_error_content_still_counts_as_used_elsewhere(content_db, state):
    sessions = content_db
    async with sessions() as session, session.begin():
        await add_catalog(session, 1)
        first_bot, _ = await add_bot(session, 1)
    await drain(sessions)
    async with sessions() as session, session.begin():
        row = await session.get(ManagedBot, first_bot.id)
        row.status, row.revision = state, row.revision + 1
        await content.record_state(session, row, state, NOW + timedelta(hours=1))
        second_bot, _ = await add_bot(session, 2)
    await drain(sessions)
    async with sessions() as session:
        notice = await session.scalar(select(ContentNotification).where(ContentNotification.kind == "forced_repeat"))
        assert notice.details["bot_id"] == second_bot.id and notice.details["uses"] == 2
        assert notice.details["other_bots"] == [{"id": first_bot.id, "title": first_bot.title}]
        assert await session.scalar(select(func.count(BundleAssignment.id)).where(
            BundleAssignment.revoked_at.is_(None))) == 2


@pytest.mark.asyncio
async def test_release_replay_is_noop_and_does_not_reset_history_time(content_db):
    sessions = content_db
    async with sessions() as session, session.begin():
        _, instance = await add_bot(session, 1)
        await content.release_instance(session, instance.id, NOW + timedelta(hours=1))
        trigger = await session.get(AllocationTrigger, 1)
        generation = trigger.generation
        await content.release_instance(session, instance.id, NOW + timedelta(days=1))
        await session.refresh(trigger)
        assert trigger.generation == generation
    async with sessions() as session:
        assert (await session.get(ProgramAssignment, instance.id)).ended_at == NOW + timedelta(hours=1)
        assert await session.scalar(select(func.count(ContentEvent.id)).where(ContentEvent.kind == "instance_released")) == 1
        assert await session.scalar(select(func.count(InstanceStateHistory.id)).where(
            InstanceStateHistory.state == "detached")) == 1
