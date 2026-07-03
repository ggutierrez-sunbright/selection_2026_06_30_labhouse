"""The per-type ingest queues (one broker, three durable queues)."""

from faststream.rabbit import RabbitQueue

from ...config import settings
from .schemas import RecordType


def queue_name(record_type: RecordType) -> str:
    return f"{settings.ingest_queue_prefix}.{record_type.value}s"


# declare=True (default): every connector ensures its own topology idempotently - the
# publisher via the client's start(), the matcher's subscribers on connect. Redeclaring
# an existing durable queue is a no-op.
INGEST_QUEUES: dict[RecordType, RabbitQueue] = {
    record_type: RabbitQueue(queue_name(record_type), durable=True) for record_type in RecordType
}
