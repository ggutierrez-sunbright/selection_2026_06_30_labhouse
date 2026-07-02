"""Integration tests for the ingest store. Require a live Postgres.

Run with:  DATABASE_URL=... pytest -m integration
"""

import uuid
from typing import Any

import pytest

from attribution_engine.db import SessionLocal
from attribution_engine.ingest.schemas import RecordType
from attribution_engine.ingest.service import IngestOutcome, store_record

pytestmark = pytest.mark.integration


def _click(cid: str) -> dict[str, Any]:
    return {
        "type": "click",
        "click_id": cid,
        "ts": "2026-06-01T10:00:00Z",
        "campaign_id": "",
        "ip": "ipA",
        "user_agent": "UA",
    }


async def test_store_click_accepted_then_duplicate() -> None:
    cid = f"c-{uuid.uuid4()}"
    async with SessionLocal() as session:
        first = await store_record(session, _click(cid))
    async with SessionLocal() as session:
        second = await store_record(session, _click(cid))

    assert first.outcome is IngestOutcome.ACCEPTED
    assert first.record_type is RecordType.CLICK
    assert first.record_id == cid
    assert second.outcome is IngestOutcome.DUPLICATE


async def test_store_event_persists_and_dedupes() -> None:
    eid = f"e-{uuid.uuid4()}"
    payload: dict[str, Any] = {
        "type": "event",
        "event_id": eid,
        "device_id": "d1",
        "event_name": "initial_purchase",
        "ts": "2026-06-01T11:00:00Z",
        "revenue": "9.99",
        "currency": "USD",
        "properties": '{"duration": "1w"}',
    }
    async with SessionLocal() as session:
        first = await store_record(session, payload)
        second = await store_record(session, payload)

    assert first.outcome is IngestOutcome.ACCEPTED
    assert first.record_type is RecordType.EVENT
    assert second.outcome is IngestOutcome.DUPLICATE
