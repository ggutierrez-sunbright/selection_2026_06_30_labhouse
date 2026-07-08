"""
attribution matcher:
consumer entry point for the three ingest queues.

subscribe to the ingest queues (clicks, installs, events)
an on-startup hook declares the queues and dlqs, so queues are self-provisioned
each decoded record is handed to a per-type handler.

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
from datetime import timedelta
from typing import Annotated

from faststream import AckPolicy, Context, ContextRepo, Depends, FastStream

from ..config import settings
from ..conversions.build import InAppEvent
from ..conversions.store import ConversionStore
from ..conversions.store_pg import build_conversion_store
from ..conversions.trigger import fire_for_event, fire_for_settled_install
from ..db import Database, build_database
from ..messaging.adnetwork.publisher import ConversionPublisher, build_conversion_publisher
from ..messaging.ingest.client import build_ingest_client
from ..messaging.ingest.queues import INGEST_QUEUES
from ..messaging.ingest.schemas import ClickIn, EventIn, InstallIn, RecordType
from .fingerprint import install_fingerprint, parse_click
from .models import Verdict
from .scoring import attribute, build_gates, build_scorers
from .store import MatchStore
from .store_pg import build_pg_store

logger = logging.getLogger("attribution.matcher")

# same client as the publish side: owns the mains + dlqs, so ensure_topology
# declares the dead-letter targets too
consumer = build_ingest_client()
broker = consumer.broker


@asynccontextmanager
async def lifespan(context: ContextRepo) -> AsyncIterator[None]:
    """Own the DB pool and the conversion publisher for the app's lifetime and register them in the context,
    Under the fan-out design the matcher also holds the per-network broker connections the publisher owns.
    Setup runs before the ingest broker connects, teardown after it closes."""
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

# strategy set is stateless and config-driven, so build it once at import.
_M = settings.matcher
_GATES = build_gates(_M)
_SCORERS = build_scorers(_M)
_WINDOW = timedelta(hours=_M.attribution_window_hours)
_RECENCY = timedelta(hours=_M.recency_tiebreak_hours)


def get_store(database: Annotated[Database, Context()]) -> MatchStore:
    """MatchStore provider injected into the handlers via Depends
    The store is a thin, stateless wrapper over the pooled Database the lifespan put in the context"""
    return build_pg_store(database)


def get_conv_store(database: Annotated[Database, Context()]) -> ConversionStore:
    """ConversionStore provider for the fan-out trigger
    """
    return build_conversion_store(database)


@app.after_startup
async def ensure_topology() -> None:
    """Declare the DLQs (and redeclare the mains idempotently) once the broker is connected"""
    await consumer.declare()


@broker.subscriber(INGEST_QUEUES[RecordType.CLICK], ack_policy=AckPolicy.NACK_ON_ERROR)
async def on_click(
    click: ClickIn,
    store: Annotated[MatchStore, Depends(get_store, cast=False)],
    conv_store: Annotated[ConversionStore, Depends(get_conv_store, cast=False)],
    publisher: Annotated[ConversionPublisher, Context()],
) -> None:
    """triggered on click
    records its fingerprint, then re-attributes any install it may belong to but arrived too late

    unless we're dealing with a late click, the for loop is empty. but if there's a late click
    it could be attributed to an install (with more recent ts) already sitting in the db
    """
    logger.info("click received id=%s ts=%s", click.click_id, click.ts.isoformat())
    fp = parse_click(click.click_id, click.ts, click.ip, click.user_agent)
    await store.save_click(fp)
    if fp.is_bot:
        return

    for settled in await store.settled_installs_for(fp, _WINDOW):
        candidates = await store.candidate_clicks(settled.install, _WINDOW)  # now includes fp
        result = attribute(
            settled.install, candidates, _GATES, _SCORERS, _M.match_threshold, _M.match_margin, recency_margin=_RECENCY
        )
        if result.verdict != settled.verdict or result.winning_click_id != settled.winning_click_id:
            await store.save_attribution(settled.install.id, result)
            logger.info(
                "re-attributed install=%s %s->%s winner=%s (late click=%s)",
                settled.install.id,
                settled.verdict.value,
                result.verdict.value,
                result.winning_click_id,
                click.click_id,
            )
            if result.verdict == Verdict.WEB and settled.verdict != Verdict.WEB:
                # attribution-triggered fan-out: this late click just settled the install web.
                # replay its already-stored events (the click<->install join carries none).
                await fire_for_settled_install(settled.install.id, publisher, conv_store)
            # NOTE(attribution retraction): a flip AWAY from web (web -> organic/ambiguous)
            # cannot un-send a conversion the networks already dedup-accepted as they expose no delete
            # Documented limitation, not handled here; web-ward flips are the common case.


@broker.subscriber(INGEST_QUEUES[RecordType.INSTALL], ack_policy=AckPolicy.NACK_ON_ERROR)
async def on_install(
    install: InstallIn,
    store: Annotated[MatchStore, Depends(get_store, cast=False)],
    conv_store: Annotated[ConversionStore, Depends(get_conv_store, cast=False)],
    publisher: Annotated[ConversionPublisher, Context()],
) -> None:
    """triggered on app install
    fetches candidate clicks, scores them, writes the verdict
    all of an install's clicks precede it, so at arrival the candidate set is complete except for clicks still in flight
    """
    logger.info("install received id=%s device=%s ts=%s", install.install_id, install.device_id, install.ts.isoformat())
    fp = install_fingerprint(
        install.install_id, install.ts, install.platform, install.os_version, install.device_model, install.ip
    )
    await store.save_install(fp)
    candidates = await store.candidate_clicks(fp, _WINDOW)
    result = attribute(fp, candidates, _GATES, _SCORERS, _M.match_threshold, _M.match_margin, recency_margin=_RECENCY)
    await store.save_attribution(install.install_id, result)
    if result.verdict == Verdict.WEB:
        # attribution-triggered fan-out: the install settled web, so replay any events already
        # stored for its device (events arriving later come via on_event)
        # redundant on a duplicate install delivery but dedupe-safe via the stable event_id.
        await fire_for_settled_install(install.install_id, publisher, conv_store)


@broker.subscriber(INGEST_QUEUES[RecordType.EVENT], ack_policy=AckPolicy.NACK_ON_ERROR)
async def on_event(
    event: EventIn,
    conv_store: Annotated[ConversionStore, Depends(get_conv_store, cast=False)],
    publisher: Annotated[ConversionPublisher, Context()],
) -> None:
    """trigerred by a raw in-app event
    already stored by ingest (raw_events). here we try the event-triggered part of the fan-out join:
    if the device's install is already web and the event is in the forward window, fan it out now
    otherwise it stays stored and a later web flip replays it via on_install / on_click (the attribution-triggered part)
    """
    logger.info("event received id=%s device=%s name=%s", event.event_id, event.device_id, event.event_name)
    attribution = await conv_store.device_attribution(event.device_id)
    in_app = InAppEvent(
        event_id=event.event_id,
        device_id=event.device_id,
        event_name=event.event_name,
        ts=event.ts,
        revenue=event.revenue,
        currency=event.currency,
        properties=event.properties or {},
    )
    await fire_for_event(in_app, attribution, publisher, conv_store)
