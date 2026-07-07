"""retry policy: a small decorator that re-attempts a transient delivery in-process.

catches ``TransientDeliveryError`` and only that - a transient failure of the payload's delivery -
and retries the wrapped call up to ``attempts`` times, honoring the network's ``Retry-After`` when it
set one else full-jitter exponential backoff (see backoff). every other exception (a permanent
delivery reject, a validation error, a plain bug) passes straight through untouched, for the caller
to route to the DLQ or a requeue. after the last attempt the transient error is re-raised.
"""

import asyncio
import functools
import random
from collections.abc import Awaitable, Callable

from .http import Accepted, TransientDeliveryError

DeliverFn = Callable[..., Awaitable[Accepted]]


def backoff_delay(attempt: int, *, base: float = 0.5, cap: float = 30.0) -> float:
    ceiling = min(cap, base * 2**attempt)
    return random.uniform(ceiling / 2, ceiling)


def with_backoff(attempts: int = 3, *, base: float = 0.5, cap: float = 30.0) -> Callable[[DeliverFn], DeliverFn]:
    """retry the wrapped delivery on TransientDeliveryError, backing off between tries."""

    def decorator(fn: DeliverFn) -> DeliverFn:
        @functools.wraps(fn)
        async def wrapper(*args: object, **kwargs: object) -> Accepted:
            attempt = 0
            while True:
                try:
                    return await fn(*args, **kwargs)
                except TransientDeliveryError as exc:
                    attempt += 1
                    if attempt >= attempts:
                        raise  # exhausted; let the caller decide (DLQ)
                    delay = exc.retry_after
                    if delay is None:
                        delay = backoff_delay(attempt, base=base, cap=cap)
                    await asyncio.sleep(delay)

        return wrapper

    return decorator
