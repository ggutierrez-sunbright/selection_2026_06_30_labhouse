"""Unit tests for the delayed-send sweep. No database, no broker: a fake store hands out claimed
sends and a fake publisher collects (or refuses) them, so these assert the claim -> publish ->
record outcome flow, not the SQL (that lives in the integration test)."""

from datetime import UTC, datetime, timedelta

import pytest

from attribution_engine.conversions.build import ScheduledSend
from attribution_engine.conversions.scheduler import sweep_once, wait_until_ready
from attribution_engine.messaging.adnetwork.schemas import Conversion

T0 = datetime(2026, 3, 31, 18, 0, tzinfo=UTC)


class FakePublisher:
    def __init__(self, *, fail: bool = False) -> None:
        self.published: list[Conversion] = []
        self._fail = fail

    async def publish(self, conversion: Conversion) -> None:
        if self._fail:
            raise RuntimeError("network down")
        self.published.append(conversion)


class FakeStore:
    """serves one batch of due sends, then records how each one resolved."""

    def __init__(self, due: list[ScheduledSend]) -> None:
        self._due = due
        self.delivered: list[ScheduledSend] = []
        self.failed: list[tuple[ScheduledSend, str]] = []

    async def check_ready(self) -> None:
        return None

    async def claim_due(self, worker: str, now: datetime, batch: int) -> list[ScheduledSend]:
        claimed, self._due = self._due[:batch], self._due[batch:]
        return claimed

    async def mark_delivered(self, send: ScheduledSend, worker: str) -> None:
        self.delivered.append(send)

    async def mark_failed(self, send: ScheduledSend, worker: str, detail: str) -> None:
        self.failed.append((send, detail))


def _send(source_event_id: str = "src-1", ts: datetime = T0) -> ScheduledSend:
    return ScheduledSend(
        source_event_id=source_event_id,
        device_id="dev-1",
        conversion_type="trial_qualified",
        event_ts=ts,
        due_at=ts + timedelta(hours=3),
    )


async def test_claimed_send_is_published_and_marked_delivered() -> None:
    pub, store = FakePublisher(), FakeStore([_send()])
    fired = await sweep_once(store, pub, "w-1", T0 + timedelta(hours=3), batch=100)

    assert fired == 1
    assert [c.conversion_type for c in pub.published] == ["trial_qualified"]
    assert len(store.delivered) == 1
    assert store.failed == []


async def test_publish_failure_marks_failed_not_delivered() -> None:
    pub, store = FakePublisher(fail=True), FakeStore([_send()])
    fired = await sweep_once(store, pub, "w-1", T0 + timedelta(hours=3), batch=100)

    # claimed and attempted, but the send did not land, so it stays retriable
    assert fired == 1
    assert store.delivered == []
    assert [detail for _s, detail in store.failed] == ["network down"]


async def test_one_bad_send_does_not_block_the_rest() -> None:
    # the publisher fails only the first, so the batch must still deliver the other two
    class FlakyPublisher(FakePublisher):
        async def publish(self, conversion: Conversion) -> None:
            if conversion.device_id == "dev-bad":
                raise RuntimeError("boom")
            self.published.append(conversion)

    bad = ScheduledSend(
        source_event_id="src-bad",
        device_id="dev-bad",
        conversion_type="trial_qualified",
        event_ts=T0,
        due_at=T0 + timedelta(hours=3),
    )
    store = FakeStore([bad, _send("src-a"), _send("src-b")])
    fired = await sweep_once(store, FlakyPublisher(), "w-1", T0 + timedelta(hours=3), batch=100)

    assert fired == 3
    assert len(store.delivered) == 2
    assert len(store.failed) == 1


async def test_empty_batch_is_a_noop() -> None:
    pub, store = FakePublisher(), FakeStore([])
    fired = await sweep_once(store, pub, "w-1", T0, batch=100)

    assert fired == 0
    assert pub.published == []


class ReadinessStore:
    """a store whose check_ready fails the first `fail_first` probes, then passes."""

    def __init__(self, fail_first: int) -> None:
        self._left = fail_first
        self.probes = 0

    async def check_ready(self) -> None:
        self.probes += 1
        if self._left > 0:
            self._left -= 1
            raise RuntimeError("schema not there yet")


async def test_wait_until_ready_returns_once_ready() -> None:
    store = ReadinessStore(fail_first=0)
    await wait_until_ready(store, attempts=5, delay=0)  # type: ignore[arg-type]
    assert store.probes == 1


async def test_wait_until_ready_retries_then_succeeds() -> None:
    store = ReadinessStore(fail_first=2)
    await wait_until_ready(store, attempts=5, delay=0)  # type: ignore[arg-type]
    # two failed probes then a passing one, so it never entered the loop empty-handed
    assert store.probes == 3


async def test_wait_until_ready_gives_up_after_attempts() -> None:
    store = ReadinessStore(fail_first=99)
    with pytest.raises(RuntimeError):
        await wait_until_ready(store, attempts=3, delay=0)  # type: ignore[arg-type]
    # exactly the budget of attempts, then it raised rather than looping forever
    assert store.probes == 3
