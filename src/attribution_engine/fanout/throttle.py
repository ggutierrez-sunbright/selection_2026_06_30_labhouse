"""client-side rate limiter: keep a worker under its network's rate cap.

holds each acquire until at least 1/rps has passed since the last one,
so a single worker paces itself instead of leaning on the network's 429s
it is per process, several replicas of one network's pool do not coordinate,
so the effective ceiling is rps * replicas
so with enough traffic and more than one worker we will have 429s
"""

import asyncio
import time


class RateLimiter:
    def __init__(self, rps: int) -> None:
        # rps <= 0 would divide by zero; treat it as "one per second" rather than unbounded.
        self._min_interval = 1.0 / max(1, rps)
        self._lock = asyncio.Lock()
        self._next_at = 0.0  # monotonic clock instant the next send is allowed

    async def acquire(self) -> None:
        """block until this worker is allowed to send again, then reserve the next slot."""
        async with self._lock:
            now = time.monotonic()
            wait = self._next_at - now
            if wait > 0:
                await asyncio.sleep(wait)
                now = time.monotonic()
            # never schedule the next slot in the past, or a burst after idle would all fire at once
            self._next_at = max(now, self._next_at) + self._min_interval
