"""fan-out stage: the producer side that turns matched in-app events into conversions.

runs in the matcher process (see DESIGN, "attribution + fan-out"), not the delivery workers.
a base in-app event on a ``web`` install is built into one or more conversions (this module),
persisted to the outbox and published to the per-network queues (later slices). building is a pure,
deterministic function of the event - same event always yields the same conversions with the same
stable ids - so retries and replays collapse on the networks' ``event_id`` dedupe.
"""
