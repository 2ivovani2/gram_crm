"""Small, fenced analytics receipts. Never retain the submitted Telegram content."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .db import session_factory
from .models import ViewAnalysisRequest


@dataclass
class AnalysisObservation:
    update_id: int
    attempt: str
    attempt_number: int = 1
    targets: int = 0
    accepted: bool = False
    successful: int = 0
    failed: int = 0
    depth: int = 0


observation: ContextVar[AnalysisObservation | None] = ContextVar("view_analysis_observation", default=None)


def start(update_id: int, attempt_number: int = 1) -> AnalysisObservation:
    return AnalysisObservation(update_id, uuid4().hex, attempt_number)


def prepare(targets: int) -> None:
    current = observation.get()
    if current and not current.targets:
        current.targets = min(20, targets)


async def recovered(session: AsyncSession, owner_id: int) -> bool:
    current = observation.get()
    if not current or not current.targets:
        return False
    return bool(
        await session.scalar(
            select(ViewAnalysisRequest.update_id).where(
                ViewAnalysisRequest.update_id == current.update_id,
                ViewAnalysisRequest.owner_id == owner_id,
                ViewAnalysisRequest.status == "processing",
            )
        )
    )


async def accept(session: AsyncSession, owner_id: int, now: datetime) -> None:
    current = observation.get()
    if not current or not current.targets or current.accepted:
        return
    row = await session.scalar(
        insert(ViewAnalysisRequest)
        .values(
            update_id=current.update_id,
            owner_id=owner_id,
            accepted_at=now,
            kind="network" if current.targets > 1 else "channel",
            target_count=current.targets,
            status="processing",
            attempt=current.attempt,
            attempt_number=current.attempt_number,
        )
        .on_conflict_do_update(
            index_elements=[ViewAnalysisRequest.update_id],
            set_={"attempt": current.attempt, "attempt_number": current.attempt_number},
            where=(ViewAnalysisRequest.status == "processing")
            & (ViewAnalysisRequest.owner_id == owner_id)
            & (ViewAnalysisRequest.attempt_number <= current.attempt_number),
        )
        .returning(ViewAnalysisRequest.update_id)
    )
    current.accepted = row is not None


def result(successful: int, failed: int) -> None:
    current = observation.get()
    if current and current.accepted:
        current.successful += successful
        current.failed += failed


async def finish(current: AnalysisObservation, interrupted: bool) -> None:
    if not current.accepted or interrupted:
        return  # Inbox retry resumes this receipt with a new fenced attempt.
    status = (
        "completed"
        if current.successful and not current.failed
        else "partial"
        if current.successful
        else "failed"
    )
    async with session_factory() as session, session.begin():
        await session.execute(
            update(ViewAnalysisRequest)
            .where(
                ViewAnalysisRequest.update_id == current.update_id,
                ViewAnalysisRequest.attempt == current.attempt,
                ViewAnalysisRequest.status == "processing",
            )
            .values(
                status=status,
                completed_at=datetime.now(UTC),
                successful_count=current.successful,
                failed_count=current.failed,
            )
        )
