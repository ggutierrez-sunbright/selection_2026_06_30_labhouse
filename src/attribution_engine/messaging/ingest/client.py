"""The ingest messaging client: publish and subscribe over the ingest queues

same client both ways: the api publishes through it, the matcher takes its broker to subscribe
no module-level instance: each entry point builds its own with build_ingest_client and owns its lifecycle
(the api on app.state, the matcher, provisioner, and tests in their own scope)
provision is the console-script entry (provision-ingest-queues): build a client, declare the queues, exit
provisioning is optional for correctness:
- the api declares on start()
- the matcher declares on startup
- the script gives ops/CI one command to ensure the queues creation up front
"""

import asyncio

from ...config import settings
from ..client import MessagingClient
from .queues import INGEST_DLQS, INGEST_QUEUES

# the client owns both the main queues and their DLQs,
# so declaring the topology (start()/provision) creates the dead-letter targets too
INGEST_TOPOLOGY = (*INGEST_QUEUES.values(), *INGEST_DLQS.values())


def build_ingest_client() -> MessagingClient:
    return MessagingClient(settings.rabbitmq_url, INGEST_TOPOLOGY)


async def _provision() -> None:
    async with build_ingest_client().lifespan():
        pass  # start() connected and declared the queues; nothing else to do


def provision() -> None:
    asyncio.run(_provision())
