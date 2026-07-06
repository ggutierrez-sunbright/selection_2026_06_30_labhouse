"""ad-network delivery messaging client, generic over the network.

build_adnetwork_client(network, config) returns a client bound to that network's own broker,
owning its conversion queue + dlq. build_active_adnetwork_clients() builds one per enabled
network, from the process settings by default or an injected AdNetworkSettings.
"""

import asyncio

from ...config import AdNetworkSettings, NetworkConfig, settings
from ..client import MessagingClient
from .queues import network_topology
from .schemas import Network


def build_adnetwork_client(network: Network, config: NetworkConfig) -> MessagingClient:
    """The delivery client for one network: its own broker (from config) plus its queues."""
    return MessagingClient(config.broker_url, network_topology(network))


def build_active_adnetwork_clients(adnetwork: AdNetworkSettings | None = None) -> dict[Network, MessagingClient]:
    """A client per enabled network. Defaults to the process settings; pass one to inject (tests)."""
    adnetwork = adnetwork if adnetwork is not None else settings.adnetwork
    return {name: build_adnetwork_client(name, cfg) for name, cfg in adnetwork.networks.enabled().items()}


async def _provision() -> None:
    # declare each enabled network's queues; one broker each, so one client at a time
    for client in build_active_adnetwork_clients().values():
        async with client.lifespan():
            pass


def provision() -> None:
    asyncio.run(_provision())
