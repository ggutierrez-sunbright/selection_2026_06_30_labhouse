"""the fan-out trigger:
coordinator that turns an eligible in-app event into conversions and routes them

fan-out is a join on device_id, fired by whichever side becomes true last, so there are two entry points:

- fire_for_event: an in-app event arrived. fan out iff its device's install is already web
  AND the event falls in the 30-day forward window (event-triggered)
- fire_for_settled_install: an install just settled web (incl. late-click re-attribution)
  replay that device's already-stored events (attribution-triggered)

both paths funnel through the same _build_and_route:
build (pure, stable ids) -> publish the immediate conversions to the per-network queues -> schedule the delayed ones

the two paths are race lock-free:
if both fire for one event they build the same stable event_id and the networks dedupe,
so the worst case is a harmless double-send, never a double-count
"""

from datetime import datetime, timedelta
from typing import Protocol

from ..config import settings
from ..matcher.models import Verdict
from ..messaging.adnetwork.schemas import Conversion
from .build import InAppEvent, build_conversions
from .store import ConversionStore, DeviceAttribution


class Publisher(Protocol):
    """the dumb transport the trigger needs: drop a frozen conversion onto the network queues.
    typed as a protocol (not the concrete ConversionPublisher) so the trigger stays decoupled
    from the delivery layer and is testable with a fake."""

    async def publish(self, conversion: Conversion) -> None: ...


def _within_forward_window(event_ts: datetime, install_ts: datetime) -> bool:
    """event_ts in ``[install_ts, install_ts + forward_window_days]`` - the business rule from
    README section 4. events before the install or past the window are stored, never forwarded."""
    window = timedelta(days=settings.matcher.forward_window_days)
    return install_ts <= event_ts <= install_ts + window


async def _build_and_route(event: InAppEvent, publisher: Publisher, store: ConversionStore) -> None:
    """build one event's conversions and route them: immediate to the network queues, delayed to
    the durable schedule. build returns empty for non-eligible events (renewal, etc.), so this is
    a no-op for them. idempotent end to end - stable event_ids dedupe re-published conversions
    and the schedule insert is a no-op on its natural key - so a retried handler is safe."""
    result = build_conversions(event)
    for conversion in result.immediate:
        await publisher.publish(conversion)
    for send in result.scheduled:
        await store.schedule_send(send)


async def fire_for_event(
    event: InAppEvent,
    attribution: DeviceAttribution | None,
    publisher: Publisher,
    store: ConversionStore,
) -> None:
    """event-triggered fan-out: the event just arrived. fan out only if the device's install is
    already ``web`` and the event is in the forward window; otherwise the event stays stored and
    a later ``web`` flip replays it via ``fire_for_settled_install``."""
    if attribution is None or attribution.verdict != Verdict.WEB:
        return
    if not _within_forward_window(event.ts, attribution.install_ts):
        return
    await _build_and_route(event, publisher, store)


async def fire_for_settled_install(
    install_id: str,
    publisher: Publisher,
    store: ConversionStore,
) -> None:
    """attribution-triggered fan-out: the install just settled ``web``. its click<->install
    marriage carries no events, so fetch the install's already-stored events inside the forward
    window and fan them out. the fetch is windowed in the store, so every returned event is
    eligible."""
    for event in await store.events_for_install(install_id):
        await _build_and_route(event, publisher, store)
