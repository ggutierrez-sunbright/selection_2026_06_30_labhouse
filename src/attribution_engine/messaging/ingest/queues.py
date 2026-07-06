"""ingest queues(per event type):
- broker
- three durable quorum queues + their dlqs.

with quorum queues we can let rabbit track how many times a message was delivered
when it reaches the delivery limit, it is sent to dlq
"""

from faststream.rabbit import RabbitQueue

from ...config import settings
from ..queues import quorum_queue_with_dlq
from .schemas import RecordType


def queue_name(record_type: RecordType) -> str:
    return f"{settings.ingest_queue_prefix}.{record_type.value}s"


def dlq_name(record_type: RecordType) -> str:
    return f"{queue_name(record_type)}.dlq"


# main + dlq per event type, from the shared helper. every connector redeclares these
# idempotently (publisher and subscribers); redeclaring with the same args is a no-op.
_topology = {
    record_type: quorum_queue_with_dlq(
        queue_name(record_type), dlq_name(record_type), delivery_limit=settings.ingest_delivery_limit
    )
    for record_type in RecordType
}
INGEST_QUEUES: dict[RecordType, RabbitQueue] = {rt: main for rt, (main, _dlq) in _topology.items()}
INGEST_DLQS: dict[RecordType, RabbitQueue] = {rt: dlq for rt, (_main, dlq) in _topology.items()}
