"""
fan-out delivery:
- per-network workers that transport frozen conversions to the ad networks in native format
- one worker pool per network (own broker, own throttle, own backoff, own DLQ)
- a worker reads its queue, renders the convertion into that network's payload with its adapter,
  posts it, and acks / retries / dead-letters by the outcome.
"""
