# Infrastructure

The services that run, and how data moves between them. Diagram first, details below.

![Services](services.png)

All app services share one Docker image. Each runs a different command. To scale a
pool, run more replicas of that command.

## App services

- API — Ingest (`uvicorn app.ingest:api`). Receives events from the replay harness.
  Stamps `received_at`, drops obvious bots, publishes raw events to the ingest queues.
  Stateless, so it can't lose events and scales flat.
- Attribution + fan-out router (`python -m app.workers.attribution`). Reads the ingest
  queues. Matches installs to clicks by fingerprint, writes verdicts and edges to
  Postgres, handles late-click re-attribution. On a `web` verdict it mints frozen
  conversions and routes them to the per-network queues. No network calls here.
- Network workers (`python -m app.workers.network <net>`). One pool per network. Each
  reads its own `conv.<net>` queue, shapes the conversion for that network, POSTs it.
  Ack on success, re-enqueue with backoff on failure, dead-letter after N tries. A down
  network only stalls its own pool.
- Scheduler (`python -m app.workers.scheduler`). Handles the +3h `trial_qualified` sends.
  Claims due rows from Postgres, mints the conversion, drops it into the per-network
  queues. Re-reads state at fire time, so a cancellation can suppress the send.

## Messaging

Four RabbitMQ brokers, one per failure domain. `rabbitmq-ingest` holds the ingest queues
(`ingest.{clicks,installs,events}`). `rabbitmq-meta`, `rabbitmq-tiktok` and
`rabbitmq-google` each hold that network's conv queue plus its DLQ. A broker per network
means a stuck or crashed broker only affects its own network. You can stop one and watch
the others keep delivering.

Manual ack means nothing is lost on a crash. A max length per queue caps a stuck queue.
The router keeps a per-network enqueue state in the outbox, so a broker that's down at
publish time only delays its own copy, not all three.

Local dev runs single-node brokers. Prod runs quorum queues on a 3-node cluster
(Raft-replicated, not the deprecated mirrored queues), with publisher confirms and
`pause_minority`. A thin queue-port sits in front, so SQS replaces it in the cloud and HA
comes for free.

> The diagram groups the three delivery brokers into one box for readability.

## Data

- Postgres primary. Source of truth: raw inputs, attribution edges and verdicts,
  scheduled sends, delivery log. Serves writes and decision reads (candidate fetch,
  current verdict). These never hit the replica.
- Postgres read replica. Async copy for analytics only: stats, rollups, dashboards.
  Staleness is fine here. Keeps heavy queries off the write path.

## Observability

- OTel Collector. One OTLP sink. Every service pushes traces and metrics to it. It
  aggregates across replicas, so we avoid per-worker scrape problems.
- Prometheus. Metrics: ingest lag (`received_at − event_ts`), delivery success and
  latency per network, queue depth, DLQ count.
- Grafana. Dashboards and alerts over Prometheus. Alerts on DLQ depth, ingest lag,
  delivery failures.

## Provided

- Replay harness. Streams the CSVs at the ingest API. Can add duplicates, reordering,
  late clicks.
- Mock ad networks. The three targets behind one server. Each dedupes on `event_id`,
  rate-limits, and fails at random.

## Flow

Replay -> API -> ingest queues -> attribution (match, mint, route) -> conv queues -> network
workers -> mock networks. The scheduler feeds delayed sends into the conv queues. Postgres
holds state. The collector, Prometheus and Grafana handle telemetry.
