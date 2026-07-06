"""Shared queue topology: a durable quorum queue paired with its dead-letter queue.

Both the ingest and the adnetwork sides declare the same shape - a quorum main queue that
counts deliveries and dead-letters to a sibling DLQ once past a limit, so a poison message
parks instead of looping. The definition lives here once; each domain names its queues and
picks its own delivery limit.
"""

from faststream.rabbit import QueueType, RabbitQueue


def quorum_queue_with_dlq(name: str, dlq_name: str, *, delivery_limit: int) -> tuple[RabbitQueue, RabbitQueue]:
    """A durable quorum queue that dead-letters to its DLQ after ``delivery_limit`` deliveries,
    plus the DLQ itself. Returns ``(main, dlq)``; declaring both makes the dead-letter target
    exist. The main's routing key is the DLQ's name, so the two are wired together by name.
    """
    dlq = RabbitQueue(dlq_name, queue_type=QueueType.QUORUM, durable=True)
    main = RabbitQueue(
        name,
        queue_type=QueueType.QUORUM,
        durable=True,
        arguments={
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": dlq_name,
            "x-delivery-limit": delivery_limit,
        },
    )
    return main, dlq
