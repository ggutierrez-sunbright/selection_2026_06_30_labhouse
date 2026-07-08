"""Integration tests for the ingest store. Require a live Postgres and broker.

Run with:  DATABASE_URL=... RABBITMQ_URL=... pytest -m integration
"""

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import aio_pika
import pytest

from attribution_engine.config import settings
from attribution_engine.db import Database
from attribution_engine.ingest.service import IngestOutcome, store_record
from attribution_engine.messaging.client import MessagingClient
from attribution_engine.messaging.ingest.client import build_ingest_client
from attribution_engine.messaging.ingest.queues import queue_name
from attribution_engine.messaging.ingest.schemas import RecordType

pytestmark = pytest.mark.integration


@pytest.fixture(scope="session")
async def ingest(disposable_broker: None) -> AsyncIterator[MessagingClient]:
    # disposable_broker points rabbitmq_url at an isolated <vhost>_test,
    # so a live matcher on the shared / vhost can't drain the message this test publishes and gets back

    # start() connects and declares the queues (idempotent), held open for the session
    client = build_ingest_client()
    await client.start()
    yield client
    await client.stop()


def _click(cid: str) -> dict[str, Any]:
    return {
        "type": "click",
        "click_id": cid,
        "ts": "2026-06-01T10:00:00Z",
        "campaign_id": "",
        "ip": "ipA",
        "user_agent": "UA",
    }


async def test_store_click_accepted_then_duplicate(database: Database, ingest: MessagingClient) -> None:
    cid = f"c-{uuid.uuid4()}"
    async with database.session() as session:
        first = await store_record(session, ingest, _click(cid))
    async with database.session() as session:
        second = await store_record(session, ingest, _click(cid))

    assert first.outcome is IngestOutcome.ACCEPTED
    assert first.record_type is RecordType.CLICK
    assert first.record_id == cid
    assert second.outcome is IngestOutcome.DUPLICATE


async def test_store_event_persists_and_dedupes(database: Database, ingest: MessagingClient) -> None:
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
    async with database.session() as session:
        first = await store_record(session, ingest, payload)
        second = await store_record(session, ingest, payload)

    assert first.outcome is IngestOutcome.ACCEPTED
    assert first.record_type is RecordType.EVENT
    assert second.outcome is IngestOutcome.DUPLICATE


async def test_stored_record_lands_on_its_queue(database: Database, ingest: MessagingClient) -> None:
    """End to end: storing a record publishes the validated record to that type's queue."""
    cid = f"c-{uuid.uuid4()}"
    conn = await aio_pika.connect_robust(settings.rabbitmq_url)
    try:
        channel = await conn.channel()
        # Passive get: the queue must already have been provisioned, not created here.
        queue = await channel.get_queue(queue_name(RecordType.CLICK))
        await queue.purge()  # isolate from other tests' messages

        async with database.session() as session:
            await store_record(session, ingest, _click(cid))

        message = await queue.get(no_ack=True, timeout=5)
        assert message is not None
        body = json.loads(message.body)
        assert body["type"] == "click"
        assert body["click_id"] == cid
    finally:
        await conn.close()
