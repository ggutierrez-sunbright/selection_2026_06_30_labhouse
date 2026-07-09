"""
attribution matcher:
consumer entry point for the three ingest queues.

subscribe to the ingest queues (clicks, installs, events)
an on-startup hook declares the queues and dlqs, so queues are self-provisioned
each decoded record is handed to the matcher service (service.py), so the handlers stay thin

a message is leased and acked only after its handler returns normally.
- crash mid-work -> nothing acked -> the broker redelivers on channel loss.
- handler raises -> NACK_ON_ERROR nacks with requeue -> transient failure is retried.
quorum queue counts deliveries and dead-letters <queue>.dlq after n retries.
downstream writes are idempotent on the id, so redelivered duplicates are not a problem.

TODO: reconsider NACK_ON_ERROR retries every failure the same way.
exception handling within the subscribers should tell apart transient (network/DB/429) retries
vs permanent (bad data / business-logic reject) rejects straight to the DLQ.
i think faststream allows something like that with faststream.exceptions
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from faststream import AckPolicy, Context, ContextRepo, Depends, FastStream

from ..config import settings
from ..conversions.store import ConversionStore
from ..conversions.store_pg import build_conversion_store
from ..db import Database, build_database
from ..messaging.adnetwork.publisher import ConversionPublisher, build_conversion_publisher
from ..messaging.ingest.client import build_ingest_client
from ..messaging.ingest.queues import INGEST_QUEUES
from ..messaging.ingest.schemas import ClickIn, EventIn, InstallIn, RecordType
from .service import AttributionPolicy, process_click, process_event, process_install
from .store import MatchStore
from .store_pg import build_pg_store

logger = logging.getLogger("attribution.matcher")

# same client as the publish side: owns the mains + dlqs, so ensure_topology
# declares the dead-letter targets too
consumer = build_ingest_client()
broker = consumer.broker


@asynccontextmanager
async def lifespan(context: ContextRepo) -> AsyncIterator[None]:
    """own the DB pool and the conversion publisher for the app's lifetime and register them in the context.
    under the fan-out design the matcher also holds the per-network broker connections the publisher owns.
    setup runs before the ingest broker connects, teardown after it closes."""
    database = build_database()
    await database.start()
    context.set_global("database", database)
    publisher = build_conversion_publisher()
    await publisher.start()
    context.set_global("publisher", publisher)
    try:
        yield
    finally:
        await publisher.stop()
        await database.stop()


app = FastStream(broker, lifespan=lifespan)

# the strategies and windows are stateless and config-driven, so build the policy once at import.
_POLICY = AttributionPolicy.from_settings(settings.matcher)


def get_match_store(database: Annotated[Database, Context()]) -> MatchStore:
    """MatchStore provider injected into the handlers via Depends.
    a thin stateless wrapper over the pooled Database the lifespan put in the context."""
    return build_pg_store(database)


def get_conv_store(database: Annotated[Database, Context()]) -> ConversionStore:
    """ConversionStore provider for the fan-out trigger."""
    return build_conversion_store(database)


@app.after_startup
async def ensure_topology() -> None:
    """declare the DLQs (and redeclare the mains idempotently) once the broker is connected."""
    await consumer.declare()


@broker.subscriber(INGEST_QUEUES[RecordType.CLICK], ack_policy=AckPolicy.NACK_ON_ERROR)
async def on_click(
    click: ClickIn,
    match_store: Annotated[MatchStore, Depends(get_match_store, cast=False)],
    conv_store: Annotated[ConversionStore, Depends(get_conv_store, cast=False)],
    publisher: Annotated[ConversionPublisher, Context()],
) -> None:
    logger.info("click received id=%s ts=%s", click.click_id, click.ts.isoformat())
    await process_click(click, match_store, conv_store, publisher, _POLICY)


@broker.subscriber(INGEST_QUEUES[RecordType.INSTALL], ack_policy=AckPolicy.NACK_ON_ERROR)
async def on_install(
    install: InstallIn,
    match_store: Annotated[MatchStore, Depends(get_match_store, cast=False)],
    conv_store: Annotated[ConversionStore, Depends(get_conv_store, cast=False)],
    publisher: Annotated[ConversionPublisher, Context()],
) -> None:
    logger.info("install received id=%s device=%s ts=%s", install.install_id, install.device_id, install.ts.isoformat())
    await process_install(install, match_store, conv_store, publisher, _POLICY)


@broker.subscriber(INGEST_QUEUES[RecordType.EVENT], ack_policy=AckPolicy.NACK_ON_ERROR)
async def on_event(
    event: EventIn,
    conv_store: Annotated[ConversionStore, Depends(get_conv_store, cast=False)],
    publisher: Annotated[ConversionPublisher, Context()],
) -> None:
    logger.info("event received id=%s device=%s name=%s", event.event_id, event.device_id, event.event_name)
    await process_event(event, conv_store, publisher)
