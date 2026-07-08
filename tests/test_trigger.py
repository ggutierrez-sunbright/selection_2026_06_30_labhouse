"""Unit tests for the fan-out trigger. No database, no broker: the publisher and store are
fakes that just collect what the trigger routed, so these assert the join/eligibility logic
(build wiring is covered by test_conversions)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from attribution_engine.conversions.build import InAppEvent, ScheduledSend
from attribution_engine.conversions.store import DeviceAttribution
from attribution_engine.conversions.trigger import fire_for_event, fire_for_settled_install
from attribution_engine.matcher.models import Verdict
from attribution_engine.messaging.adnetwork.schemas import Conversion

T0 = datetime(2026, 3, 31, 18, 0, tzinfo=UTC)


class FakePublisher:
    def __init__(self) -> None:
        self.published: list[Conversion] = []

    async def publish(self, conversion: Conversion) -> None:
        self.published.append(conversion)


class FakeStore:
    def __init__(self, events: list[InAppEvent] | None = None) -> None:
        self._events = events or []
        self.scheduled: list[ScheduledSend] = []

    async def events_for_install(self, install_id: str) -> list[InAppEvent]:
        return self._events

    async def schedule_send(self, send: ScheduledSend) -> None:
        self.scheduled.append(send)

    async def device_attribution(self, device_id: str) -> DeviceAttribution | None:
        raise NotImplementedError


def _trial(device_id: str = "dev-1", ts: datetime = T0) -> InAppEvent:
    return InAppEvent(event_id="e-trial", device_id=device_id, event_name="trial_started", ts=ts)


def _purchase(ts: datetime = T0) -> InAppEvent:
    return InAppEvent(
        event_id="e-buy",
        device_id="dev-1",
        event_name="initial_purchase",
        ts=ts,
        revenue=Decimal("9.99"),
        currency="USD",
        properties={"product_id": "invoices_899_1w_3dt"},
    )


def _attr(verdict: Verdict, install_ts: datetime = T0) -> DeviceAttribution:
    return DeviceAttribution(install_id="i-1", install_ts=install_ts, verdict=verdict, winning_click_id=None)


async def test_event_not_web_fans_out_nothing() -> None:
    pub, store = FakePublisher(), FakeStore()
    for verdict in (Verdict.PENDING, Verdict.ORGANIC, Verdict.AMBIGUOUS):
        await fire_for_event(_trial(), _attr(verdict), pub, store)
    assert pub.published == []
    assert store.scheduled == []


async def test_event_no_install_fans_out_nothing() -> None:
    pub, store = FakePublisher(), FakeStore()
    await fire_for_event(_trial(), None, pub, store)
    assert pub.published == []


async def test_web_trial_publishes_ip_ts_and_schedules_qualified() -> None:
    pub, store = FakePublisher(), FakeStore()
    await fire_for_event(_trial(ts=T0 + timedelta(days=5)), _attr(Verdict.WEB), pub, store)
    # trial_started -> ip_ts now + trial_qualified scheduled.
    assert [c.conversion_type for c in pub.published] == ["ip_ts"]
    assert [s.conversion_type for s in store.scheduled] == ["trial_qualified"]


async def test_web_purchase_publishes_ip_ts_and_recurring() -> None:
    pub, store = FakePublisher(), FakeStore()
    await fire_for_event(_purchase(ts=T0 + timedelta(days=1)), _attr(Verdict.WEB), pub, store)
    assert [c.conversion_type for c in pub.published] == ["ip_ts", "initial_purchase_weekly"]
    assert store.scheduled == []


async def test_web_but_outside_forward_window_fans_out_nothing() -> None:
    pub, store = FakePublisher(), FakeStore()
    # before the install, and long after the 30-day window: both excluded.
    await fire_for_event(_trial(ts=T0 - timedelta(hours=1)), _attr(Verdict.WEB), pub, store)
    await fire_for_event(_trial(ts=T0 + timedelta(days=40)), _attr(Verdict.WEB), pub, store)
    assert pub.published == []
    assert store.scheduled == []


async def test_settled_install_replays_stored_events() -> None:
    pub = FakePublisher()
    # the store already windowed these; the trigger builds each. a renewal fans out nothing.
    store = FakeStore(
        events=[
            _trial(ts=T0 + timedelta(days=2)),
            InAppEvent(event_id="e-ren", device_id="dev-1", event_name="renewal", ts=T0 + timedelta(days=3)),
        ]
    )
    await fire_for_settled_install("i-1", pub, store)
    assert [c.conversion_type for c in pub.published] == ["ip_ts"]
    assert [s.conversion_type for s in store.scheduled] == ["trial_qualified"]
