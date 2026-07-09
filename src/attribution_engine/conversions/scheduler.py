"""the delayed-send scheduler:
a standalone process that fires scheduled_conversions once they come due (today only trial_qualified, +3h)

no queue drives this one, a clock does, so it is a plain asyncio loop rather than a broker consumer:
each tick claims a batch of due rows, builds each conversion and publishes it to the network queues,
then closes the send in the append-only lifecycle log

the claim is the only place a real now() enters the fan-out, and it decides only WHEN a send fires,
never WHAT: the conversion's id and payload come from the source event ts the row carries, so a send
built now, on a retry, or on a replay is byte for byte the same and the networks dedupe it

owns its own DB pool and its own ConversionPublisher (the per-network broker connections), the same
publisher the matcher uses inline. run it as:

    uv run python -m attribution_engine.conversions.scheduler

the long-lived loop is the simplest thing that works here. on k8s we would instead run the sweep as a
CronJob with concurrencyPolicy Forbid, so one job never overlaps the next. the claim already tolerates
overlap (SKIP LOCKED plus the lease), so Forbid is belt and suspenders, not a correctness need.
"""

import asyncio
import contextlib
import logging
import os
import socket
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime

from ..config import settings
from ..db import build_database
from ..messaging.adnetwork.publisher import ConversionPublisher, build_conversion_publisher
from .build import build_scheduled
from .store import SchedulerStore
from .store_pg import PgConversionStore, build_conversion_store
from .trigger import Publisher

logger = logging.getLogger("attribution.scheduler")


@asynccontextmanager
async def publisher_lifespan() -> AsyncIterator[ConversionPublisher]:
    publisher = build_conversion_publisher()
    try:
        await publisher.start()
        yield publisher
    finally:
        await publisher.stop()


async def wait_until_ready(store: SchedulerStore, attempts: int, delay: float) -> None:
    """block until the store is ready to sweep, or give up and raise.

    the migrations run in a separate service, so a cold-start scheduler can reach the DB before the
    schema exists. probe here instead of letting the first sweep race and fail. the retries live only
    here: once this passes the schema is there for good, so the loop can trust it.
    if it never comes up we raise, and the store never yields."""
    for attempt in range(1, attempts + 1):
        try:
            await store.check_ready()
            return
        except Exception:
            if attempt == attempts:
                logger.error("store not ready after %d attempts, giving up", attempts)
                raise
            logger.warning("store not ready (%d/%d), waiting %ss", attempt, attempts, delay)
            await asyncio.sleep(delay)


@asynccontextmanager
async def conversion_store_lifespan() -> AsyncIterator[PgConversionStore]:
    # the store the lifespan hands out is ready to sweep: gate on the readiness probe before yielding,
    # so a cold start waits out the migrations here rather than racing the first sweep.
    cfg = settings.scheduler
    async with build_database().lifespan() as db:
        store = build_conversion_store(db)
        await wait_until_ready(store, cfg.startup_max_attempts, cfg.startup_probe_interval_seconds)
        yield store


async def sweep_once(store: SchedulerStore, publisher: Publisher, worker: str, now: datetime, batch: int) -> int:
    """one sweep: claim the due sends, fire each, and record the outcome. returns how many were claimed

    a claimed send that fails to publish is marked failed, not lost: it stays non-terminal
    so a later sweep reclaims it. one bad send never blocks the rest of the batch"""
    claimed = await store.claim_due(worker, now, batch)
    for send in claimed:
        conversion = build_scheduled(send)
        try:
            await publisher.publish(conversion)
        except Exception as exc:
            logger.warning("send failed event_id=%s -> will retry (%s)", conversion.event_id, exc)
            await store.mark_failed(send, worker, str(exc))
            continue
        await store.mark_delivered(send, worker)
        logger.info("fired conversion_type=%s event_id=%s", send.conversion_type, conversion.event_id)
    return len(claimed)


async def run() -> None:
    """own the DB pool and the publisher, then sweep on a fixed interval.

    an AsyncExitStack owns both resources, so each is torn down in reverse order however we leave,
    a clean shutdown or an exception mid-loop. the store lifespan gates on readiness before it yields,
    so entering it already means the schema is there. past that the loop is strict, an error is
    unexpected, so it kills the process for a restart (which re-gates) rather than being swallowed."""
    cfg = settings.scheduler
    worker = f"{socket.gethostname()}:{os.getpid()}"  # who claimed, recorded on each lifecycle row
    async with AsyncExitStack() as stack:
        publisher = await stack.enter_async_context(publisher_lifespan())
        store = await stack.enter_async_context(conversion_store_lifespan())
        logger.info("scheduler up worker=%s interval=%ss batch=%s", worker, cfg.sweep_interval_seconds, cfg.batch_size)
        while True:
            fired = await sweep_once(store, publisher, worker, datetime.now(UTC), cfg.batch_size)
            # drain a full batch back to back, only idle when the last sweep came up short
            if fired < cfg.batch_size:
                await asyncio.sleep(cfg.sweep_interval_seconds)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run())


if __name__ == "__main__":
    main()
