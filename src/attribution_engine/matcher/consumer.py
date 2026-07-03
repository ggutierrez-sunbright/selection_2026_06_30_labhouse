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

from faststream import AckPolicy, FastStream

from ..messaging.ingest.client import build_ingest_client
from ..messaging.ingest.queues import INGEST_QUEUES
from ..messaging.ingest.schemas import ClickIn, EventIn, InstallIn, RecordType

logger = logging.getLogger("attribution.matcher")

# same client as the publish side: owns the mains + dlqs, so ensure_topology
# declares the dead-letter targets too
consumer = build_ingest_client()
broker = consumer.broker
app = FastStream(broker)


@app.after_startup
async def ensure_topology() -> None:
    """Declare the DLQs (and redeclare the mains, idempotently) once connected."""
    await consumer.declare()


@broker.subscriber(INGEST_QUEUES[RecordType.CLICK], ack_policy=AckPolicy.NACK_ON_ERROR)
async def on_click(click: ClickIn) -> None:
    """A landing-page click. Records its fingerprint and looks for an install to match."""
    logger.info("click received id=%s ts=%s", click.click_id, click.ts.isoformat())
    # TODO(attribution): persist click fingerprint, re-attempt match against settled installs.


@broker.subscriber(INGEST_QUEUES[RecordType.INSTALL], ack_policy=AckPolicy.NACK_ON_ERROR)
async def on_install(install: InstallIn) -> None:
    """An app install. Fetches candidate clicks, scores them, writes the verdict."""
    logger.info("install received id=%s device=%s ts=%s", install.install_id, install.device_id, install.ts.isoformat())
    # TODO(attribution): fetch candidate clicks, score, record edges + verdict.


@broker.subscriber(INGEST_QUEUES[RecordType.EVENT], ack_policy=AckPolicy.NACK_ON_ERROR)
async def on_event(event: EventIn) -> None:
    """A raw in-app event. Stored now; forwarded once its install settles as `web`."""
    logger.info("event received id=%s device=%s name=%s", event.event_id, event.device_id, event.event_name)
    # TODO(attribution): store event; if the device's install is already `web`, trigger fan-out.
