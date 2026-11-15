"""Content identities, durable calendars and allocation history; instances are ProgramAssignment."""
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .models import Base, utcnow


class BundleMedia(Base):
    __tablename__ = "partners_bundle_media"
    __table_args__ = (UniqueConstraint("catalog_item_id", "position"), CheckConstraint("position >= 0", name="partners_bundle_media_position_check"))
    catalog_item_id: Mapped[int] = mapped_column(ForeignKey("partners_catalog_item.id", ondelete="RESTRICT"),
                                                primary_key=True)
    media_id: Mapped[str] = mapped_column(ForeignKey("partners_media.id", ondelete="RESTRICT"), primary_key=True)
    position: Mapped[int] = mapped_column(Integer)


class InstanceStateHistory(Base):
    __tablename__ = "partners_instance_state"
    __table_args__ = (UniqueConstraint("instance_id", "bot_revision", "state"),
                     CheckConstraint("state IN ('connecting','active','paused','error','detaching','detached')", name="partners_instance_state_state_check"),
                     Index("partners_instance_state_asof", "instance_id", "occurred_at", "id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[int] = mapped_column(ForeignKey("partners_program_assignment.id", ondelete="RESTRICT"))
    bot_revision: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(24))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ContentCycle(Base):
    __tablename__ = "partners_content_cycle"
    __table_args__ = (UniqueConstraint("instance_id", "cycle_key"),
                     CheckConstraint("target BETWEEN 0 AND 15 AND assigned BETWEEN 0 AND target", name="partners_content_cycle_check"),
                     CheckConstraint("status IN ('pending','complete','skipped','closed')", name="partners_content_cycle_status_check"),
                     Index("partners_content_cycle_pending", "instance_id", "boundary_at", "id",
                           postgresql_where=text("status = 'pending'")))
    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[int] = mapped_column(ForeignKey("partners_program_assignment.id", ondelete="RESTRICT"))
    cycle_key: Mapped[str] = mapped_column(String(16))
    boundary_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    target: Mapped[int] = mapped_column(Integer, default=15)
    assigned: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BundleAssignment(Base):
    __tablename__ = "partners_bundle_assignment"
    __table_args__ = (UniqueConstraint("instance_id", "bundle_id"),
                     Index("partners_bundle_assignment_uses", "bundle_id", "publication_version",
                           postgresql_where=text("revoked_at IS NULL")),
                     Index("partners_bundle_assignment_cycle", "cycle_id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    instance_id: Mapped[int] = mapped_column(ForeignKey("partners_program_assignment.id", ondelete="RESTRICT"))
    bundle_id: Mapped[int] = mapped_column(ForeignKey("partners_catalog_item.id", ondelete="RESTRICT"))
    cycle_id: Mapped[int] = mapped_column(ForeignKey("partners_content_cycle.id", ondelete="RESTRICT"))
    publication_version: Mapped[int] = mapped_column(Integer)
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_reason: Mapped[str | None] = mapped_column(String(32))


class AllocationTrigger(Base):
    __tablename__ = "partners_allocation_trigger"
    __table_args__ = (Index("partners_allocation_due", "due_at",
                           postgresql_where=text("generation > processed_generation")),)
    program_id: Mapped[int] = mapped_column(ForeignKey("partners_program.id", ondelete="RESTRICT"), primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, default=1)
    processed_generation: Mapped[int] = mapped_column(Integer, default=0)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ContentCalendar(Base):
    __tablename__ = "partners_content_calendar"
    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    next_boundary_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_instance_id: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ContentEvent(Base):
    __tablename__ = "partners_content_event"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_key: Mapped[str] = mapped_column(String(160), unique=True)
    kind: Mapped[str] = mapped_column(String(48))
    instance_id: Mapped[int | None] = mapped_column(ForeignKey("partners_program_assignment.id", ondelete="RESTRICT"))
    bundle_id: Mapped[int | None] = mapped_column(ForeignKey("partners_catalog_item.id", ondelete="RESTRICT"))
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ContentNotification(Base):
    __tablename__ = "partners_content_notification"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_key: Mapped[str] = mapped_column(String(160), unique=True)
    kind: Mapped[str] = mapped_column(String(48))
    message: Mapped[str] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
