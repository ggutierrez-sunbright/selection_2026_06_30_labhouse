"""conversions tables: the durable delayed-send schedule + its append-only lifecycle log.

the scheduled_conversions fact and its scheduled_send_events log belong to the fan-out, not the matcher,
so they live here. they register on the same Base as everything else, so alembic autogen picks them up
(imported in alembic/env.py).
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import BigInteger, DateTime, Enum, ForeignKeyConstraint, Index, Numeric, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..models import Base


class ScheduledConversion(Base):
    """an immutable fact:
    a conversion to build and deliver later (today only trial_qualified, 3h after the trial start)
    derived from the source trial_started event, so nothing on this row is ever patched
    its lifecycle (claimed -> delivered) lives in an append-only log (ScheduledSendEvent), never as a mutable column

    durable so it still fires after a crash/restart
    self-contained: the row carries everything for the Conversion, so firing never re-reads the source event
    re-firing is safe (the conversion re-builds to the same stable id and the networks dedupe)
    the send log is an optimization to skip redundant work, not a correctness gate.
    """

    __tablename__ = "scheduled_conversions"

    # (source event, conversion type) is the natural key: one trial_started schedules one
    # trial_qualified, so a redelivered trial_started never inserts a duplicate row.
    source_event_id: Mapped[str] = mapped_column(String, primary_key=True)
    conversion_type: Mapped[str] = mapped_column(String, primary_key=True)
    device_id: Mapped[str] = mapped_column(String, index=True)  # for the cancellation validity check
    event_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # source ts: the id + Conversion.event_ts
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # event_ts + delay; when to fire
    revenue: Mapped[Decimal | None] = mapped_column(Numeric)
    currency: Mapped[str | None] = mapped_column(String)
    properties: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # the scheduler sweeps for due rows (then filters out ones already terminal in the log): index due_at.
    __table_args__ = (Index("ix_scheduled_due", "due_at"),)


class SendState(StrEnum):
    # PENDING is not a member: it is the absence of any log row for a scheduled conversion.
    CLAIMED = "claimed"  # a scheduler locked the fact row and is sending it now
    DELIVERED = "delivered"  # dropped onto the per-network delivery queues
    FAILED = "failed"  # a send attempt errored; a later sweep re-claims (not terminal)
    CANCELLED = "cancelled"  # suppressed at fire time (e.g. a cancellation within the 3h)


class ScheduledSendEvent(Base):
    """append-only lifecycle log for a scheduled conversion: one row per state transition

    current state of a (source_event_id, conversion_type) = the latest row by id
    no row = PENDING
    terminal states (delivered, cancelled) end the lifecycle
    on claimed(stale)/failed the row is re-processed
    the scheduler never mutates the ScheduledConversion fact. it appends here instead
    the full firing history (who claimed, when delivered, retries) survives and replays cleanly.
    """

    __tablename__ = "scheduled_send_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    source_event_id: Mapped[str] = mapped_column(String)
    conversion_type: Mapped[str] = mapped_column(String)
    state: Mapped[SendState] = mapped_column(Enum(SendState, native_enum=False, length=16))
    worker: Mapped[str | None] = mapped_column(String)  # who claimed, for audit
    detail: Mapped[str | None] = mapped_column(String)  # failure reason / cancellation cause
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        ForeignKeyConstraint(
            ["source_event_id", "conversion_type"],
            ["scheduled_conversions.source_event_id", "scheduled_conversions.conversion_type"],
        ),
        # latest-state lookup per scheduled conversion: scanned backward for ORDER BY id DESC LIMIT 1.
        Index("ix_send_event_latest", "source_event_id", "conversion_type", "id"),
    )
