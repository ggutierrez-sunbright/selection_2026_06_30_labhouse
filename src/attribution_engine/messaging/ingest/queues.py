"""ingest queues(per event type):
- broker
- three durable quorum queues + their dlqs.

with quorum queues we can let rabbit track how many times a message was delivered
when it reaches the delivery limit, it is sent to dlq
"""

from faststream.rabbit import QueueType, RabbitQueue

from ...config import settings
from .schemas import RecordType


def queue_name(record_type: RecordType) -> str:
    return f"{settings.ingest_queue_prefix}.{record_type.value}s"


def dlq_name(record_type: RecordType) -> str:
    return f"{queue_name(record_type)}.dlq"


INGEST_DLQS: dict[RecordType, RabbitQueue] = {
    record_type: RabbitQueue(dlq_name(record_type), queue_type=QueueType.QUORUM, durable=True)
    for record_type in RecordType
}

# main queues. quorum + delivery-limit + dead-letter route to the matching dlq
# every connector redeclares these idempotently (publisher and subscribers)
# redeclaring with same args is a no-op
INGEST_QUEUES: dict[RecordType, RabbitQueue] = {
    record_type: RabbitQueue(
        queue_name(record_type),
        queue_type=QueueType.QUORUM,
        durable=True,
        arguments={
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": dlq_name(record_type),
            "x-delivery-limit": settings.ingest_delivery_limit,
        },
    )
    for record_type in RecordType
}
