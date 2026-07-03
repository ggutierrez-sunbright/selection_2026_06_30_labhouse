"""Ingest schema tests: discrimination, blank->None, properties parsing."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from attribution_engine.messaging.ingest.schemas import ClickIn, EventIn, InstallIn, record_adapter


def test_click_discriminated_and_blank_campaign_to_none() -> None:
    rec = record_adapter.validate_python(
        {
            "type": "click",
            "click_id": "c1",
            "ts": "2026-06-01T10:00:00Z",
            "campaign_id": "",  # nullable, blank in CSV
            "ip": "ip-hash",
            "user_agent": "Mozilla/5.0",
        }
    )
    assert isinstance(rec, ClickIn)
    assert rec.campaign_id is None
    assert rec.ts == datetime(2026, 6, 1, 10, 0, tzinfo=UTC)


def test_install_discriminated() -> None:
    rec = record_adapter.validate_python(
        {
            "type": "install",
            "install_id": "i1",
            "device_id": "d1",
            "ts": "2026-06-01T10:05:00Z",
            "ip": "ip-hash",
            "device_model": "iPhone17Pro",
            "os_version": "26.4.1",
            "platform": "ios",
        }
    )
    assert isinstance(rec, InstallIn)
    assert rec.device_id == "d1"


def test_event_parses_properties_json_string_and_revenue() -> None:
    rec = record_adapter.validate_python(
        {
            "type": "event",
            "event_id": "e1",
            "device_id": "d1",
            "event_name": "initial_purchase",
            "ts": "2026-06-01T11:00:00Z",
            "revenue": "9.99",
            "currency": "USD",
            "properties": '{"product_id": "sub_1w", "duration": "1w"}',
        }
    )
    assert isinstance(rec, EventIn)
    assert rec.revenue == Decimal("9.99")
    assert rec.properties == {"product_id": "sub_1w", "duration": "1w"}


def test_event_blank_revenue_and_missing_properties() -> None:
    rec = record_adapter.validate_python(
        {
            "type": "event",
            "event_id": "e2",
            "device_id": "d1",
            "event_name": "renewal",
            "ts": "2026-06-01T11:00:00Z",
            "revenue": "",
            "currency": "",
            "properties": "",
        }
    )
    assert isinstance(rec, EventIn)
    assert rec.revenue is None
    assert rec.currency is None
    assert rec.properties is None


def test_unknown_type_rejected() -> None:
    with pytest.raises(ValidationError):
        record_adapter.validate_python({"type": "nope", "id": "x"})
