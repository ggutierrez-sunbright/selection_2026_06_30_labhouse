"""matcher tables: parsed click fingerprints + the attribution result (verdict + edges).

kept separate from the raw ingest tables (models.py): raw stays immutable, the verdict
mutates (organic -> web on a late click), so it lives on its own row. these register on
the same Base, so alembic autogen picks them up (imported in alembic/env.py).
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..models import Base


class Platform(StrEnum):
    IOS = "ios"
    ANDROID = "android"
    OTHER = "other"  # desktop / crawler / anything that can't match a mobile install


class Verdict(StrEnum):
    PENDING = "pending"  # not matched yet
    WEB = "web"  # one click clearly won
    ORGANIC = "organic"  # no click good enough
    AMBIGUOUS = "ambiguous"  # several clicks too close to call


class ClickFingerprint(Base):
    """a click after UA parsing + normalization, ready to match.

    the coarse candidate-lookup key is (platform, os_major, event_ts):
    an install pulls a small candidate pile with a range scan on that index, then the strategies score each
    bots are stored (for audit purposes) with is_bot=True and excluded from candidate queries
    """

    __tablename__ = "click_fingerprints"

    click_id: Mapped[str] = mapped_column(ForeignKey("raw_clicks.click_id"), primary_key=True)
    event_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    platform: Mapped[str | None] = mapped_column(String)
    os_family: Mapped[str | None] = mapped_column(String)
    os_version: Mapped[str | None] = mapped_column(String)  # normalized, e.g. "26.3.1"
    os_major: Mapped[int | None] = mapped_column(Integer)
    device_brand: Mapped[str | None] = mapped_column(String)  # normalized lower, e.g. "samsung"
    device_model: Mapped[str | None] = mapped_column(String)  # normalized lower, e.g. "sm-s938u"
    ip: Mapped[str | None] = mapped_column(String)
    is_bot: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (Index("ix_click_fp_lookup", "platform", "os_major", "event_ts"),)


class InstallFingerprint(Base):
    """an install after normalization, ready to match. mirror of ClickFingerprint.

    kept as its own table (not rebuilt from raw_installs on every read) so a late click looking for installs
    gets the same candidate index the forward path has: (platform, os_major, event_ts)
    the mutable verdict lives separately on InstallAttribution, so this row stays immutable like the click
    """

    __tablename__ = "install_fingerprints"

    install_id: Mapped[str] = mapped_column(ForeignKey("raw_installs.install_id"), primary_key=True)
    event_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    platform: Mapped[str | None] = mapped_column(String)
    os_family: Mapped[str | None] = mapped_column(String)
    os_version: Mapped[str | None] = mapped_column(String)  # normalized, e.g. "26.3.1"
    os_major: Mapped[int | None] = mapped_column(Integer)
    device_brand: Mapped[str | None] = mapped_column(String)  # normalized lower, e.g. "samsung"
    device_model: Mapped[str | None] = mapped_column(String)  # normalized lower, e.g. "sm-s938u"
    ip: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (Index("ix_install_fp_lookup", "platform", "os_major", "event_ts"),)


class InstallAttribution(Base):
    """append-only decision log: one row per verdict decision for an install, newest wins

    a late click re-attributes by APPENDING a superseding row, never patching in place
    full decision history stored, replay reproduces the same append sequence rather than depending on mutation order
    the current verdict for an install is the latest row by id
    no row at all means PENDING (an install not yet processed)
    so PENDING is never stored

    zero edges is not the same as 'not processed':
    organic stores a decision row with no edges, PENDING stores nothing
    so the verdict is explicit on the row, not inferred from edge count

    the decision's qualifying edges hang off attribution_id, frozen with the decision that produced them
    """

    __tablename__ = "install_attributions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    install_id: Mapped[str] = mapped_column(ForeignKey("raw_installs.install_id"))
    verdict: Mapped[Verdict] = mapped_column(Enum(Verdict, native_enum=False, length=16))
    winning_click_id: Mapped[str | None] = mapped_column(ForeignKey("raw_clicks.click_id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # latest-decision lookup: (install_id, id) btree, scanned backward for ORDER BY id DESC LIMIT 1.
    __table_args__ = (Index("ix_install_attr_latest", "install_id", "id"),)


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


class AttributionEdge(Base):
    """one scored click candidate, frozen to the decision (attribution_id) that produced it

    edges belong to a decision, not to the install: a re-attribution appends a new decision
    with its own fresh edge set, so edges are never deleted or rewritten
    they stay pinned to the verdict that scored them. the current verdict's edges are those of the latest decision

    one edge -> web, many -> ambiguous, zero -> organic; the winner is recorded (is_winner)
    not re-derived by every reader.
    """

    __tablename__ = "attribution_edges"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    attribution_id: Mapped[int] = mapped_column(ForeignKey("install_attributions.id"), index=True)
    click_id: Mapped[str] = mapped_column(ForeignKey("raw_clicks.click_id"))
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    is_winner: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (UniqueConstraint("attribution_id", "click_id", name="uq_edge_attribution_click"),)
