"""Unit tests for the matcher service flow. No broker, no database: the stores and the publisher are
fakes, so these assert the orchestration (attribute, react to the verdict, fan out) with the real
scoring. verdict-derivation edge cases live in test_matcher; the wired path in test_matcher_consumer."""

from datetime import UTC, datetime, timedelta

from attribution_engine.config import MatcherSettings
from attribution_engine.conversions.build import InAppEvent, ScheduledSend
from attribution_engine.conversions.store import DeviceAttribution
from attribution_engine.matcher.fingerprint import Fingerprint
from attribution_engine.matcher.models import Platform, Verdict
from attribution_engine.matcher.scoring import Attribution
from attribution_engine.matcher.service import (
    AttributionPolicy,
    process_click,
    process_event,
    process_install,
)
from attribution_engine.matcher.store import SettledInstall
from attribution_engine.messaging.adnetwork.schemas import Conversion
from attribution_engine.messaging.ingest.schemas import ClickIn, EventIn, InstallIn, RecordType

T0 = datetime(2026, 3, 31, 18, 0, tzinfo=UTC)
POLICY = AttributionPolicy.from_settings(MatcherSettings())

IOS_SAFARI = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.3 Mobile/15E148 Safari/604.1"  # noqa: E501
BOT_HTTP = "okhttp/4.9.1"


class FakeMatchStore:
    """serves preset candidates / settled installs, records the writes."""

    def __init__(
        self, candidates: list[Fingerprint] | None = None, settled: list[SettledInstall] | None = None
    ) -> None:
        self._candidates = candidates or []
        self._settled = settled or []
        self.saved_clicks: list[Fingerprint] = []
        self.saved_installs: list[Fingerprint] = []
        self.attributions: list[tuple[str, Attribution]] = []
        self.settled_queried = 0

    async def save_click(self, click: Fingerprint) -> None:
        self.saved_clicks.append(click)

    async def save_install(self, install: Fingerprint) -> None:
        self.saved_installs.append(install)

    async def candidate_clicks(self, install: Fingerprint, window: timedelta) -> list[Fingerprint]:
        return list(self._candidates)

    async def settled_installs_for(self, click: Fingerprint, window: timedelta) -> list[SettledInstall]:
        self.settled_queried += 1
        return list(self._settled)

    async def save_attribution(self, install_id: str, result: Attribution) -> None:
        self.attributions.append((install_id, result))


class FakeConversionStore:
    """the TriggerStore role the fan-out needs: hand back the device's verdict and its buffered events."""

    def __init__(self, events: list[InAppEvent] | None = None, attribution: DeviceAttribution | None = None) -> None:
        self._events = events or []
        self._attribution = attribution
        self.scheduled: list[ScheduledSend] = []

    async def device_attribution(self, device_id: str) -> DeviceAttribution | None:
        return self._attribution

    async def events_for_install(self, install_id: str) -> list[InAppEvent]:
        return list(self._events)

    async def schedule_send(self, send: ScheduledSend) -> None:
        self.scheduled.append(send)


class FakePublisher:
    def __init__(self) -> None:
        self.published: list[Conversion] = []

    async def publish(self, conversion: Conversion) -> None:
        self.published.append(conversion)


def _install_in(install_id: str = "i", device_id: str = "d") -> InstallIn:
    return InstallIn(
        type=RecordType.INSTALL,
        install_id=install_id,
        device_id=device_id,
        ts=T0 + timedelta(hours=1),
        ip="ip",
        os_version="26.4",
        platform="ios",
        device_model=None,
    )


def _click_in(click_id: str = "c", user_agent: str = IOS_SAFARI) -> ClickIn:
    return ClickIn(type=RecordType.CLICK, click_id=click_id, ts=T0, ip="ip", user_agent=user_agent)


def _event_in(name: str = "trial_started", device_id: str = "d") -> EventIn:
    return EventIn(
        type=RecordType.EVENT, event_id="e", device_id=device_id, event_name=name, ts=T0 + timedelta(hours=2)
    )


def _matching_click(cid: str = "c") -> Fingerprint:
    # same platform / os / ip as the install the helpers build, and earlier in time, so it qualifies web.
    return Fingerprint(id=cid, event_ts=T0, platform=Platform.IOS, os_version="26.4", os_major=26, ip="ip")


def _matching_install_fp() -> Fingerprint:
    return Fingerprint(
        id="i", event_ts=T0 + timedelta(hours=1), platform=Platform.IOS, os_version="26.4", os_major=26, ip="ip"
    )


def _trial_event() -> InAppEvent:
    return InAppEvent(event_id="e", device_id="d", event_name="trial_started", ts=T0 + timedelta(hours=2))


async def test_install_with_no_candidates_is_organic_no_fanout() -> None:
    store, conv, pub = FakeMatchStore(candidates=[]), FakeConversionStore(), FakePublisher()
    await process_install(_install_in(), store, conv, pub, POLICY)

    assert len(store.saved_installs) == 1
    assert [v.verdict for _id, v in store.attributions] == [Verdict.ORGANIC]
    assert pub.published == []


async def test_install_with_matching_click_is_web_and_replays_events() -> None:
    store = FakeMatchStore(candidates=[_matching_click()])
    conv = FakeConversionStore(events=[_trial_event()])
    pub = FakePublisher()
    await process_install(_install_in(), store, conv, pub, POLICY)

    assert [v.verdict for _id, v in store.attributions] == [Verdict.WEB]
    # settling web replays the buffered trial_started: ip_ts now + trial_qualified scheduled.
    assert [c.conversion_type for c in pub.published] == ["ip_ts"]
    assert [s.conversion_type for s in conv.scheduled] == ["trial_qualified"]


async def test_bot_click_is_recorded_but_never_attributes() -> None:
    store, conv, pub = FakeMatchStore(), FakeConversionStore(), FakePublisher()
    await process_click(_click_in(user_agent=BOT_HTTP), store, conv, pub, POLICY)

    assert len(store.saved_clicks) == 1
    assert store.settled_queried == 0  # bailed before re-attribution
    assert store.attributions == []


async def test_late_click_flips_install_to_web_and_fans_out() -> None:
    settled = SettledInstall(install=_matching_install_fp(), verdict=Verdict.ORGANIC, winning_click_id=None)
    store = FakeMatchStore(candidates=[_matching_click()], settled=[settled])
    conv = FakeConversionStore(events=[_trial_event()])
    pub = FakePublisher()
    await process_click(_click_in(), store, conv, pub, POLICY)

    # the late click settles the organic install web, so it re-attributes and replays its events.
    assert [v.verdict for _id, v in store.attributions] == [Verdict.WEB]
    assert [c.conversion_type for c in pub.published] == ["ip_ts"]


async def test_reattribution_without_change_appends_nothing() -> None:
    settled = SettledInstall(install=_matching_install_fp(), verdict=Verdict.WEB, winning_click_id="c")
    store = FakeMatchStore(candidates=[_matching_click("c")], settled=[settled])
    conv, pub = FakeConversionStore(), FakePublisher()
    await process_click(_click_in(), store, conv, pub, POLICY)

    # re-scoring lands on the same (web, c) decision, so nothing is appended and nothing re-sends.
    assert store.attributions == []
    assert pub.published == []


async def test_event_without_install_fans_out_nothing() -> None:
    conv, pub = FakeConversionStore(attribution=None), FakePublisher()
    await process_event(_event_in(), conv, pub)

    assert pub.published == []
