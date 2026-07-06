"""per-network delivery queues: one conversion queue + its dlq, per ad network.

same mechanism as ingest: a durable quorum queue that dead-letters to <queue>.dlq past the
delivery limit, poisoned message goes into quarantine.
retry is re-enqueue into this same queue. one broker per network so a client owns just its own network's topology.
"""

from faststream.rabbit import RabbitQueue

from ...config import settings
from ..queues import quorum_queue_with_dlq
from .schemas import Network


def queue_name(network: Network) -> str:
    return f"{settings.adnetwork.queue_prefix}.{network}.conversions"


def dlq_name(network: Network) -> str:
    return f"{queue_name(network)}.dlq"


def network_topology(network: Network) -> tuple[RabbitQueue, RabbitQueue]:
    """This network's owned queues: the conversion queue and its dead-letter target."""
    return quorum_queue_with_dlq(
        queue_name(network), dlq_name(network), delivery_limit=settings.adnetwork.delivery_limit
    )
