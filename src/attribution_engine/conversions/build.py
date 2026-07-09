"""build base in-app events into conversions, with a stable deterministic id per conversion.

pure and deterministic (no I/O, no clock): the same event always yields the same conversions with the
same ids, so a retry / replay / crash re-derives identical output and the networks' event_id dedupe
collapses it. the rules are README section 4:

- trial_started    -> ip_ts now  + trial_qualified 3h later (a durable scheduled send)
- initial_purchase -> ip_ts now  + initial_purchase_weekly | _yearly (by the product's duration)
- renewal / cancellation / anything else -> no fan-out

ip_ts fires for both trial_started and initial_purchase. the 30-day window and the web-verdict gate are
the caller's job (the trigger, a later slice); this module only maps an eligible event to conversions.

event_id scheme (README section 5, "stable event_id"): a seeded ULID - ULID shape (time-sortable) but
the 80-bit tail is a hash of the identity fields (source event_id + conversion_type), not random. so
the id is identical every time the same conversion is re-derived, distinct conversions of one event
(ip_ts vs initial_purchase_weekly) get distinct ids, and the time component comes from the event's own
ts (never now()), so replay at a different wall-clock reproduces the same id.
"""

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from ulid import ULID

from ..messaging.adnetwork.schemas import Conversion

# trial_qualified is sent 3h after the trial starts
# the conversion's own event_ts remains the trial-start ts, so its id is stable regardless of fire time
TRIAL_QUALIFIED_DELAY = timedelta(hours=3)

# a product's billing period, e.g. "1w" / "1y", read from properties.duration or the product_id tail
# ("invoices_899_1w_3dt" -> "1w"). the first \d+[unit] token is the billing period.
_DURATION = re.compile(r"(\d+)([dwmy])")


@dataclass(frozen=True)
class InAppEvent:
    """the building input: a base in-app event, decoupled from the ingest schema and the DB row so
    building stays pure. the trigger builds one from an EventIn (event-triggered) or a stored row
    (attribution-triggered)."""

    event_id: str
    device_id: str
    event_name: str
    ts: datetime
    revenue: Decimal | None = None
    currency: str | None = None
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ScheduledSend:
    """a conversion to build and deliver later (trial_qualified, +3h). carries everything needed to
    re-derive the exact same conversion at fire time - crucially the source event_id and the source
    ts, which drive the stable id - so the scheduler builds it deterministically, never re-inventing."""

    source_event_id: str
    device_id: str
    conversion_type: str
    event_ts: datetime  # the source event's ts: the conversion's event_ts and the id's time component
    due_at: datetime  # when to fire (event_ts + delay), computed from event_ts so it is deterministic
    revenue: Decimal | None = None
    currency: str | None = None
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConversionSet:
    """what one event builds: conversions to send now, and durable sends to schedule for later."""

    immediate: list[Conversion]
    scheduled: list[ScheduledSend]


def conversion_id(source_event_id: str, conversion_type: str, event_ts: datetime) -> str:
    """the stable seeded-ULID (as its 26-char string) for one conversion. a ULID is 6 bytes of ms
    timestamp + 10 bytes of entropy; we take the timestamp from ``event_ts`` (not now()) and the
    entropy from a hash of the identity fields, so the id is deterministic: same inputs -> same id,
    always. the string is the dedupe key the networks compare, so that is what we return."""
    time_bytes = int(event_ts.timestamp() * 1000).to_bytes(6, "big")  # 48-bit ms
    entropy = hashlib.sha256(f"{source_event_id}|{conversion_type}".encode()).digest()[:10]  # 80-bit tail
    return str(ULID.from_bytes(time_bytes + entropy))


def _build(
    conversion_type: str,
    event: InAppEvent,
    *,
    revenue: Decimal | None,
    currency: str | None,
) -> Conversion:
    """freeze one conversion for ``event``, stamping its stable id."""
    return Conversion(
        event_id=conversion_id(event.event_id, conversion_type, event.ts),
        conversion_type=conversion_type,
        device_id=event.device_id,
        event_ts=event.ts,
        revenue=revenue,
        currency=currency,
        properties=dict(event.properties),
    )


def build_scheduled(send: ScheduledSend) -> Conversion:
    """re-derive the conversion for a due scheduled send, when the scheduler fires it.

    the ScheduledSend carries the source event_id and source ts, so the id lands on the exact same
    value the schedule stored, no now() involved. the payload is identical whenever it fires, and the
    networks dedupe on it, so a re-fired or reclaimed send never double-counts."""
    return Conversion(
        event_id=conversion_id(send.source_event_id, send.conversion_type, send.event_ts),
        conversion_type=send.conversion_type,
        device_id=send.device_id,
        event_ts=send.event_ts,
        revenue=send.revenue,
        currency=send.currency,
        properties=dict(send.properties),
    )


def _recurring_type(properties: dict[str, Any]) -> str | None:
    """map a purchase's billing period to its recurring conversion, or None when unparseable.

    unit -> conversion: w -> initial_purchase_weekly, y -> initial_purchase_yearly. a product with no
    parseable duration (or an unmapped unit like d/m) yields None: we still fire ip_ts, but skip the
    recurring signal rather than guess it. the caller logs/metrics the skip."""
    raw = properties.get("duration") or properties.get("product_id")
    if not isinstance(raw, str):
        return None
    match = _DURATION.search(raw)
    if match is None:
        return None
    unit = match.group(2)
    if unit == "w":
        return "initial_purchase_weekly"
    if unit == "y":
        return "initial_purchase_yearly"
    return None  # d / m: no defined conversion, skip


def build_conversions(event: InAppEvent) -> ConversionSet:
    """map one eligible in-app event to its conversions
    the caller has already checked eligibility (web install, inside the 30-day window).
    """
    if event.event_name == "trial_started":
        # trial is free: ip_ts carries no revenue. trial_qualified fires 3h later, durably scheduled.
        ip_ts = _build("ip_ts", event, revenue=None, currency=None)
        qualified = ScheduledSend(
            source_event_id=event.event_id,
            device_id=event.device_id,
            conversion_type="trial_qualified",
            event_ts=event.ts,
            due_at=event.ts + TRIAL_QUALIFIED_DELAY,
            revenue=None,
            currency=None,
            properties=dict(event.properties),
        )
        return ConversionSet(immediate=[ip_ts], scheduled=[qualified])

    if event.event_name == "initial_purchase":
        # ip_ts carries the purchase revenue; the recurring signal (weekly/yearly) too when parseable.
        immediate = [_build("ip_ts", event, revenue=event.revenue, currency=event.currency)]
        recurring = _recurring_type(event.properties)
        if recurring is not None:
            immediate.append(_build(recurring, event, revenue=event.revenue, currency=event.currency))
        return ConversionSet(immediate=immediate, scheduled=[])

    # renewal, cancellation, anything else: stored upstream, never forwarded.
    return ConversionSet(immediate=[], scheduled=[])
