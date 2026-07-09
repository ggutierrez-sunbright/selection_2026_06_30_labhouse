"""persistence contract for the fan-out (the producer side) and the delayed-send sweeper.

kept apart from the matcher's MatchStore: that one serves the click<->install join over fingerprints,
this one serves the second join (device -> install -> verdict, plus a device's in-app events) and the
durable schedule for delayed sends.

the trigger and the scheduler depend only on these protocols, so their logic stays unit-testable
without a database. what the contracts promise is here, how Postgres delivers it is in store_pg.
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


class TriggerStore(Protocol):
    """what the fan-out trigger (the producer side) needs:
    read a device's verdict and its windowed events, and durably schedule a delayed send
    no claim methods, so the trigger's fakes stay small."""

    async def device_attribution(self, device_id: str) -> DeviceAttribution | None:
        """the current (latest-wins) verdict for device_id's install, or None if it has no install yet.
        a device with more than one install (a reinstall) resolves to the most recent one."""
        ...

    async def events_for_install(self, install_id: str) -> list[InAppEvent]:
        """the install's device events inside the forward window [install_ts, install_ts + window],
        used to replay a device's buffered events once its install settles web.

        keyed on install_id (not device_id) so both callers, on_install and on_click, hand it the one
        thing they hold. the window is a rule on event_ts (no now()), so the fetch is replay-safe.

        empty if the install is unknown."""
        ...

    async def schedule_send(self, send: ScheduledSend) -> None:
        """durably record a delayed conversion (trial_qualified, +3h).
        idempotent on the natural key (source_event_id, conversion_type), so a redelivered
        trial_started never double-schedules."""
        ...


class SchedulerStore(Protocol):
    """what the delayed-send sweeper needs: claim due sends and record how each one resolved."""

    async def check_ready(self) -> None:
        """probe that the store is ready to sweep, raising if it is not.
        the sweeper calls this at startup and waits until it passes, so it never sweeps a store
        whose schema has not landed yet."""
        ...

    async def claim_due(self, worker: str, now: datetime, batch: int) -> list[ScheduledSend]:
        """atomically claim up to batch due sends for this worker, and return them to fire.

        a send is due when due_at <= now and it is not already delivered, cancelled, or held by a live
        claim. a claim that outlives its worker is reclaimed by a later sweep, and concurrent
        schedulers never claim the same send.

        claiming is not a correctness gate: the networks dedupe on event_id, so at worst a send fires
        twice. it only spares redundant work."""
        ...

    async def mark_delivered(self, send: ScheduledSend, worker: str) -> None:
        """record the send delivered, ending its lifecycle, once its conversion reached the queues."""
        ...

    async def mark_failed(self, send: ScheduledSend, worker: str, detail: str) -> None:
        """record a claimed send that could not be published. non-terminal, so a later sweep retries it."""
        ...


class ConversionStore(TriggerStore, SchedulerStore, Protocol):
    """the full store the Postgres implementation satisfies: both roles at once.
    callers depend on the narrow role they use (TriggerStore / SchedulerStore), not on this."""
