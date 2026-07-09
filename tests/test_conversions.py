"""Conversion-building tests: the pure event -> conversions mapping and the seeded-ULID id scheme."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from attribution_engine.conversions.build import (
    TRIAL_QUALIFIED_DELAY,
    InAppEvent,
    ScheduledSend,
    build_conversions,
    build_scheduled,
    conversion_id,
)

TS = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def _event(name: str, **overrides: object) -> InAppEvent:
    base: dict[str, object] = {
        "event_id": "EVT-1",
        "device_id": "dev-1",
        "event_name": name,
        "ts": TS,
        "revenue": None,
        "currency": None,
        "properties": {},
    }
    return InAppEvent(**{**base, **overrides})  # type: ignore[arg-type]


class TestConversionId:
    """The seeded ULID (README section 5): deterministic, distinct per conversion, time-sortable."""

    def test_is_deterministic(self) -> None:
        a = conversion_id("EVT-1", "ip_ts", TS)
        b = conversion_id("EVT-1", "ip_ts", TS)
        assert a == b

    def test_shape_is_a_26_char_ulid(self) -> None:
        cid = conversion_id("EVT-1", "ip_ts", TS)
        assert len(cid) == 26
        assert set(cid) <= set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")

    def test_distinct_conversions_of_one_event_get_distinct_ids(self) -> None:
        # an initial_purchase yields ip_ts and initial_purchase_weekly - same event, different ids
        assert conversion_id("EVT-1", "ip_ts", TS) != conversion_id("EVT-1", "initial_purchase_weekly", TS)

    def test_distinct_source_events_get_distinct_ids(self) -> None:
        assert conversion_id("EVT-1", "ip_ts", TS) != conversion_id("EVT-2", "ip_ts", TS)

    def test_time_component_sorts_by_event_ts(self) -> None:
        earlier = conversion_id("EVT-9", "ip_ts", TS)
        later = conversion_id("EVT-1", "ip_ts", TS + timedelta(seconds=1))
        # time dominates the high bits, so the later event's id sorts after regardless of the hash tail
        assert earlier < later


class TestBuildTrialStarted:
    def test_fires_ip_ts_now_and_schedules_trial_qualified(self) -> None:
        result = build_conversions(_event("trial_started", properties={"product_id": "invoices_899_1w_3dt"}))

        assert [c.conversion_type for c in result.immediate] == ["ip_ts"]
        assert result.immediate[0].revenue is None  # a trial is free
        assert result.immediate[0].device_id == "dev-1"
        assert result.immediate[0].event_ts == TS

        assert len(result.scheduled) == 1
        sched = result.scheduled[0]
        assert sched.conversion_type == "trial_qualified"
        assert sched.source_event_id == "EVT-1"
        assert sched.event_ts == TS  # id + conversion event_ts key off the source ts, not the fire time
        assert sched.due_at == TS + TRIAL_QUALIFIED_DELAY
        assert TRIAL_QUALIFIED_DELAY == timedelta(hours=3)  # noqa: SIM300


class TestBuildInitialPurchase:
    def test_weekly_product_fires_ip_ts_and_weekly(self) -> None:
        result = build_conversions(
            _event(
                "initial_purchase",
                revenue=Decimal("9.99"),
                currency="USD",
                properties={"product_id": "invoices_899_1w_3dt"},
            )
        )
        assert [c.conversion_type for c in result.immediate] == ["ip_ts", "initial_purchase_weekly"]
        assert all(c.revenue == Decimal("9.99") and c.currency == "USD" for c in result.immediate)
        assert result.scheduled == []

    def test_yearly_product_fires_yearly(self) -> None:
        result = build_conversions(_event("initial_purchase", properties={"product_id": "sub_pro_1y_v2"}))
        assert [c.conversion_type for c in result.immediate] == ["ip_ts", "initial_purchase_yearly"]

    def test_duration_property_takes_precedence(self) -> None:
        result = build_conversions(_event("initial_purchase", properties={"duration": "1y", "product_id": "x_1w_y"}))
        assert result.immediate[1].conversion_type == "initial_purchase_yearly"

    def test_unparseable_duration_skips_recurring_but_keeps_ip_ts(self) -> None:
        # decision: don't guess the recurring signal from an unknown product; still fire ip_ts
        result = build_conversions(_event("initial_purchase", properties={"product_id": "legacy_bundle"}))
        assert [c.conversion_type for c in result.immediate] == ["ip_ts"]

    def test_unmapped_unit_skips_recurring(self) -> None:
        # d / m have no defined conversion -> skip (only ip_ts)
        result = build_conversions(_event("initial_purchase", properties={"duration": "30d"}))
        assert [c.conversion_type for c in result.immediate] == ["ip_ts"]


class TestBuildNoFanout:
    def test_renewal_builds_nothing(self) -> None:
        result = build_conversions(_event("renewal", revenue=Decimal("8.99"), currency="USD"))
        assert result.immediate == []
        assert result.scheduled == []

    def test_unknown_event_builds_nothing(self) -> None:
        assert build_conversions(_event("cancellation")).immediate == []


class TestBuildScheduled:
    """firing a due scheduled send re-derives the exact conversion the schedule stood for."""

    def _send(self) -> ScheduledSend:
        return ScheduledSend(
            source_event_id="EVT-1",
            device_id="dev-1",
            conversion_type="trial_qualified",
            event_ts=TS,
            due_at=TS + TRIAL_QUALIFIED_DELAY,
            revenue=Decimal("9.99"),
            currency="USD",
            properties={"product_id": "x_1w_y"},
        )

    def test_carries_the_send_fields(self) -> None:
        conversion = build_scheduled(self._send())
        assert conversion.conversion_type == "trial_qualified"
        assert conversion.device_id == "dev-1"
        assert conversion.event_ts == TS  # the source ts, not the fire time
        assert conversion.revenue == Decimal("9.99")
        assert conversion.currency == "USD"

    def test_id_keys_off_the_source_event_not_the_fire_time(self) -> None:
        # the id is the same one build would stamp for this conversion, so a scheduled fire and a
        # hypothetical immediate build collapse to one event on the networks' dedupe
        conversion = build_scheduled(self._send())
        assert conversion.event_id == conversion_id("EVT-1", "trial_qualified", TS)

    def test_is_deterministic(self) -> None:
        assert build_scheduled(self._send()).event_id == build_scheduled(self._send()).event_id


class TestBuildDeterminism:
    def test_same_event_builds_identical_ids(self) -> None:
        event = _event("initial_purchase", properties={"product_id": "invoices_899_1w_3dt"})
        first = [c.event_id for c in build_conversions(event).immediate]
        second = [c.event_id for c in build_conversions(event).immediate]
        assert first == second
