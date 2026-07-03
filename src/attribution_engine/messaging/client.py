"""Reusable broker client: connect, declare topology, publish, disconnect.

A client is configured with the queues it owns. ``start`` connects and declares
them; declaration is idempotent, so re-running it (a second process, a restart) is
a no-op as long as the queue settings match. Every connector ensures the topology
this way, so no component is special and there is no separate provisioning step to
race against.
"""

from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager

from faststream.rabbit import RabbitBroker, RabbitQueue


class MessagingClient:
    def __init__(self, url: str, queues: Iterable[RabbitQueue]) -> None:
        self._broker = RabbitBroker(url)
        self._queues = tuple(queues)

    @property
    def broker(self) -> RabbitBroker:
        """The underlying broker, for attaching subscribers on the consumer side."""
        return self._broker

    async def declare(self) -> None:
        """Declare every owned queue as configured (type, durability, DLX args). Idempotent."""
        for queue in self._queues:
            await self._broker.declare_queue(queue)

    async def start(self) -> None:
        """Connect and ensure the topology exists."""
        await self._broker.connect()
        await self.declare()

    async def stop(self) -> None:
        await self._broker.stop()

    async def publish(self, message: object, queue: RabbitQueue) -> None:
        await self._broker.publish(message, queue=queue)

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[MessagingClient]:
        await self.start()
        try:
            yield self
        finally:
            await self.stop()
