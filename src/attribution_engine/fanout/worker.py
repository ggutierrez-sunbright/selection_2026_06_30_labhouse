"""
network delivery worker:
consume one network's conversion queue and deliver each conversion to it

one process serves one network (its own broker, queue, throttle, dlq),
so a down or slow network only stalls its own pool
the network is picked from the fanout config, that lets the same image run every network's pool by env alone
launched via the create_app factory (--factory), so there is no optional module-level app:

    FANOUT_NETWORK=meta faststream run attribution_engine.fanout.worker:create_app --factory

the worker builds its one adapter up front and owns the HTTP client through the app lifespan,
served to the handler via the FastStream context - the same shape the matcher uses for its DB pool
the subscriber is thin: it takes the already-validated Conversion and hands it to deliver_conversion

three error classes, two outcomes:
- transient delivery failure (429 / 5xx / timeout / etc) -> the retry decorator re-attempts it in-process (see retry)
  if it outlives the retries -> requeue (nack), so the broker redelivers and rides out a longer outage;
  the queue's mandatory x-delivery-limit is the cap that eventually dead-letters a still-failing message
- permanent delivery failure (bad request / auth) or a bad payload -> dlq straight away, skipping the decorator
- anything else (a bug, a broker blip) -> also requeued by NACK_ON_ERROR, capped by the same delivery limit

delivery is at-least-once and the networks dedupe on ``event_id``, so a redelivered duplicate is harmless
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from faststream import AckPolicy, Context, ContextRepo, FastStream
from faststream.exceptions import RejectMessage
from pydantic import ValidationError

from attribution_engine.config import NetworkConfig
from attribution_engine.messaging.adnetwork.client import build_adnetwork_client
from attribution_engine.messaging.adnetwork.queues import network_topology
from attribution_engine.messaging.adnetwork.schemas import Conversion, Network

from .adapters import BaseAdapter, ConversionDTO, get_adapter
from .config import fanout_settings
from .http import Accepted, DeliveryClient, PermanentDeliveryError, TransientDeliveryError
from .retry import with_backoff
from .throttle import RateLimiter

logger = logging.getLogger("attribution.fanout.worker")


@with_backoff()
async def _attempt_delivery(delivery: DeliveryClient, payload: dict[str, Any], limiter: RateLimiter) -> Accepted:
    """one throttled delivery attempt. the decorator re-runs it on TransientDeliveryError"""
    await limiter.acquire()
    return await delivery.deliver(payload)


async def deliver_conversion(
    conversion: Conversion,
    *,
    network: Network,
    adapter: BaseAdapter[ConversionDTO],
    limiter: RateLimiter,
    delivery: DeliveryClient,
) -> None:
    """render one conversion and deliver it
    a permanent reject or a bad payload can't be fixed so it is dead-lettered via RejectMessage
    a transient failure that outlived the in-process retries is re-raised (like any other error),
    so the subscriber's NACK_ON_ERROR requeues it and the queue's delivery limit is the eventual DLQ cap
    """
    try:
        payload = adapter.payload(conversion)
        result = await _attempt_delivery(delivery, payload, limiter)
    except ValidationError as exc:
        logger.error("invalid payload network=%s event_id=%s -> DLQ (%s)", network, conversion.event_id, exc)
        raise RejectMessage() from exc
    except PermanentDeliveryError as exc:
        logger.error("permanent failure network=%s event_id=%s -> DLQ (%s)", network, conversion.event_id, exc.detail)
        raise RejectMessage() from exc
    except TransientDeliveryError as exc:
        # outlived the in-process retries; requeue and let the broker's delivery limit be the DLQ cap.
        logger.warning("exhausted network=%s event_id=%s -> requeue (%s)", network, conversion.event_id, exc.detail)
        raise

    logger.info("delivered network=%s event_id=%s duplicate=%s", network, conversion.event_id, result.duplicate)


def build_worker(network: Network, config: NetworkConfig) -> FastStream:
    """assemble the FastStream app for a network
    broker, adapter, throttle and HTTP client
    """
    client = build_adnetwork_client(network, config)
    broker = client.broker
    main_queue, _dlq = network_topology(network)

    # cheap, stateless, resolved once for the one network this worker serves.
    adapter = get_adapter(network)
    limiter = RateLimiter(config.rps)

    @asynccontextmanager
    async def lifespan(context: ContextRepo) -> AsyncIterator[None]:
        # the HTTP client owns a connection pool bound to the running loop, so open it here and close it on shutdown
        # the handler reaches it by injection
        delivery = DeliveryClient(config.api_base_url, config.auth_token)
        context.set_global("delivery", delivery)
        try:
            yield
        finally:
            await delivery.aclose()

    app = FastStream(broker, lifespan=lifespan)

    @app.after_startup
    async def ensure_topology() -> None:
        # declare the DLQ (and redeclare the main idempotently) once the broker is connected.
        await client.declare()

    @broker.subscriber(main_queue, ack_policy=AckPolicy.NACK_ON_ERROR)
    async def on_conversion(conversion: Conversion, delivery: Annotated[DeliveryClient, Context()]) -> None:
        # just for validation and dependency injection. the logic happens in deliver_conversion
        await deliver_conversion(conversion, network=network, adapter=adapter, limiter=limiter, delivery=delivery)

    return app


def create_app() -> FastStream:
    """application factory for faststream run ...:create_app --factory.

    builds the worker for the network in the fanout config (FANOUT_NETWORK). served_network fails loud
    if it is unset or names a network that isn't enabled - a misconfiguration, not a running worker.
    """
    network, config = fanout_settings.served_network()
    return build_worker(network, config)
