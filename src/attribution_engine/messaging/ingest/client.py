"""The ingest-side messaging client: a publish connection over the ingest queues.

No module-level instance: each entry point builds its own with ``build_ingest_client``
and owns its lifecycle (the API on ``app.state``, the provisioner and tests in their
own scope). ``provision`` is the console-script entry (``provision-queues``): build a
client, declare the queues, exit. Provisioning is optional for correctness - the API
declares on start() and the matcher's subscribers declare on connect - but it gives
ops/CI one command to ensure the topology up front.
"""

import asyncio

from ...config import settings
from ..client import MessagingClient
from .queues import INGEST_QUEUES


def build_ingest_client() -> MessagingClient:
    return MessagingClient(settings.rabbitmq_url, INGEST_QUEUES.values())


async def _provision() -> None:
    async with build_ingest_client().lifespan():
        pass  # start() connected and declared the queues; nothing else to do


def provision() -> None:
    asyncio.run(_provision())
