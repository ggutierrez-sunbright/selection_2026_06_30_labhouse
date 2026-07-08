"""persistence contract for the fan-out trigger (the producer side).

kept apart from the matcher's MatchStore: that one serves the click<->install join over fingerprints
this one serves the second join (device_id -> install -> verdict, plus the in-app events for a device)
and the durable schedule for delayed sends
the trigger and the scheduler depend only on this protocol, so their logic stays unit-testable without a database

the reads deliberately touch the RAW ingest tables (raw_installs, raw_events):
device_id is the key that ties an event to its install, and it lives only on the raw rows, not on the fingerprints
events must come from raw_events regardless, so denormalizing device_id onto the fingerprint would buy nothing
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from ..matcher.models import Verdict
from .build import InAppEvent, ScheduledSend


@dataclass(frozen=True, slots=True)
class DeviceAttribution:
    """the current verdict for a device's install, with the install's event_ts (the anchor of
    the 30-day forward window). None from the lookup means the device has no install yet."""

    install_id: str
    install_ts: datetime
    verdict: Verdict
    winning_click_id: str | None


class ConversionStore(Protocol):
    async def device_attribution(self, device_id: str) -> DeviceAttribution | None:
        """the latest install for device_id and its current (latest-wins) verdict,
        or None if the device has no install on record yet
        when a device has more than one install (a reinstall), the most recent by event_ts wins"""
        ...

    async def events_for_install(self, install_id: str) -> list[InAppEvent]:
        """every stored in-app event for the install's device inside the forward window
        [install_ts, install_ts + forward_window_days] used by the attribution-triggered path
        to replay a device's buffered events once its install settles web

        keyed on install_id (not device_id) so both callers (on_install and on_click,
        which only holds the install) use one call
        the store resolves the device and the window anchor from raw_installs
        the window is a business rule on event_ts (no now()), so the fetch is replay-safe

        empty if the install is unknown."""
        ...

    async def schedule_send(self, send: ScheduledSend) -> None:
        """record a delayed conversion (trial_qualified, +3h)
        idempotent on the natural key (source_event_id, conversion_type)
        a redelivered trial_started never double-schedules."""
        ...
