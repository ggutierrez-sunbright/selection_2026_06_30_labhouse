"""publish one built conversion to every enabled ad network's delivery queue.

this is the "route" step of the fan-out: no network I/O here, it just drops the frozen conversion onto
each network's own broker/queue (one per network). the delivery workers (fanout/) pick it up and POST
it. the same conversion goes to all three networks with the same event_id, and each network dedupes on
that id, so publishing to all three - and re-publishing on a retry - is safe.

owns one connection per network broker for the process lifetime (start/stop), the same client the
provisioner and the workers use. built from the process settings by default, or an injected
AdNetworkSettings for tests.
"""

from collections.abc import Mapping

from faststream.rabbit import RabbitQueue

from ...config import AdNetworkSettings
from ..client import MessagingClient
from .client import build_active_adnetwork_clients
from .queues import network_topology
from .schemas import Conversion, Network


class ConversionPublisher:
    """Routes each conversion to the delivery queue of every enabled network."""

    def __init__(self, clients: Mapping[Network, MessagingClient]) -> None:
        # precompute each network's (client, main queue) so publishing is a straight loop.
        self._targets: dict[Network, tuple[MessagingClient, RabbitQueue]] = {
            network: (client, network_topology(network)[0]) for network, client in clients.items()
        }

    async def start(self) -> None:
        """Connect to every network broker and ensure its queue exists."""
        for client, _queue in self._targets.values():
            await client.start()

    async def stop(self) -> None:
        for client, _queue in self._targets.values():
            await client.stop()

    async def publish(self, conversion: Conversion) -> None:
        """Publish the conversion to every enabled network's queue. Each network dedupes on
        ``event_id``, so sending to all of them (and re-sending on retry) never double-counts."""
        for client, queue in self._targets.values():
            await client.publish(conversion, queue=queue)


def build_conversion_publisher(adnetwork: AdNetworkSettings | None = None) -> ConversionPublisher:
    """A publisher wired to every enabled network. Defaults to the process settings; pass one to inject."""
    return ConversionPublisher(build_active_adnetwork_clients(adnetwork))
