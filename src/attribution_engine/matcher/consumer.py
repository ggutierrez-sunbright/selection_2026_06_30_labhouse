"""
Attribution matcher: consumer entry point for the three ingest queues.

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
from ..db import Database, build_database
from ..messaging.ingest.client import build_ingest_client
from ..messaging.ingest.queues import INGEST_QUEUES
from ..messaging.ingest.schemas import ClickIn, EventIn, InstallIn, RecordType
from .fingerprint import install_fingerprint, parse_click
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
    """Own the DB connection pool for the app's lifetime and register it in the context, so the
    handlers reach it by injection (``Context``) rather than a module global. Setup runs before
    the broker connects, teardown after it closes."""
    database = build_database()
    await database.start()
    context.set_global("database", database)
    try:
        yield
    finally:
        await database.stop()


app = FastStream(broker, lifespan=lifespan)

# strategy set is stateless and config-driven, so build it once at import.
_M = settings.matcher
_GATES = build_gates(_M)
_SCORERS = build_scorers(_M)
_WINDOW = timedelta(hours=_M.attribution_window_hours)
_RECENCY = timedelta(hours=_M.recency_tiebreak_hours)


def get_store(database: Annotated[Database, Context()]) -> MatchStore:
    """MatchStore provider injected into the handlers via ``Depends``. The store is a thin,
    stateless wrapper over the pooled ``Database`` the lifespan put in the context."""
    return build_pg_store(database)


@app.after_startup
async def ensure_topology() -> None:
    """Declare the DLQs (and redeclare the mains idempotently) once the broker is connected."""
    await consumer.declare()


@broker.subscriber(INGEST_QUEUES[RecordType.CLICK], ack_policy=AckPolicy.NACK_ON_ERROR)
async def on_click(click: ClickIn, store: Annotated[MatchStore, Depends(get_store, cast=False)]) -> None:
    """A landing-page click. Records its fingerprint, then re-attributes any install it may
    belong to but arrived too late for - the backward half of the join.

    A click is normally delivered before its install, so the loop below is usually empty. But
    delivery can reorder: a click can land *after* an install whose `ts` it still precedes. That
    install was scored without this click and may be wrong - it could have settled `organic` for
    lack of a candidate, or, because of the last-touch tiebreak, this click can be the new most
    recent winner. So every candidate install is re-scored against the now-complete click set.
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
            # TODO(fan-out): the verdict/winner changed. reconcile downstream delivery - retract a
            # conversion sent for a now-organic install, or (re)send for a newly-web one.


@broker.subscriber(INGEST_QUEUES[RecordType.INSTALL], ack_policy=AckPolicy.NACK_ON_ERROR)
async def on_install(install: InstallIn, store: Annotated[MatchStore, Depends(get_store, cast=False)]) -> None:
    """An app install. Fetches candidate clicks, scores them, writes the verdict - the forward
    half of the join. All of an install's clicks precede it, so at arrival the candidate set is
    complete except for clicks still in flight (recovered later by `on_click`)."""
    logger.info("install received id=%s device=%s ts=%s", install.install_id, install.device_id, install.ts.isoformat())
    fp = install_fingerprint(
        install.install_id, install.ts, install.platform, install.os_version, install.device_model, install.ip
    )
    await store.save_install(fp)
    candidates = await store.candidate_clicks(fp, _WINDOW)
    result = attribute(fp, candidates, _GATES, _SCORERS, _M.match_threshold, _M.match_margin, recency_margin=_RECENCY)
    await store.save_attribution(install.install_id, result)
    # TODO(fan-out): if result.verdict is WEB, this install's buffered events can now be delivered.


@broker.subscriber(INGEST_QUEUES[RecordType.EVENT], ack_policy=AckPolicy.NACK_ON_ERROR)
async def on_event(event: EventIn) -> None:
    """A raw in-app event. Stored now; forwarded once its install settles as `web`."""
    logger.info("event received id=%s device=%s name=%s", event.event_id, event.device_id, event.event_name)
    # TODO(attribution): store event; if the device's install is already `web`, trigger fan-out.
    # note the verdict is revisable (see on_click), so an event fanned out on a `web` verdict must
    # be retractable if a late click later flips that install away from `web`.
