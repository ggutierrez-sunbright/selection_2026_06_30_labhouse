# Decisions

This document reflects my train of thought, how I approached the problem, how I explored solution candidates, pros and cons, and why I chose what I chose.

Here we go.

## Contents
- [0. DISCLAIMER ON AI USAGE](#0-disclaimer-on-ai-usage)
- [1. Understanding the problem](#1-understanding-the-problem)
- [2. Decomposition](#2-decomposition)
- [3. The stack:](#3-the-stack)
- [4. Services](#4-services)
- [5. Data model and problem domain](#5-data-model-and-problem-domain)
- [6. Reliability](#6-reliability)
- [7. Scalability](#7-scalability)
- [8. Benchmarking & Stress Testing](#8-benchmarking--stress-testing)
- [9. What's missing](#9-whats-missing)

# 0. DISCLAIMER ON AI USAGE

AI has been used for this project, in different ways:

- After I drafted a couple architectures, I bounced them off to check if I was missing something obvious, and had a discussion challenging my decisions.
- Some of the project scaffolding, and most of the tests have been written by AI guided by me
- Most of the app code has been either written or heavily modified by me
- Many of the comments have been written by AI, and then heavily modified by me
- The data exploration was directed by me, but implemented by AI

All the architectural decisions and tradeoffs are mine, and I can defend every single one of them.

This document has been fully written by me.

# 1. Understanding the problem

There's a "distributed sender" that we need to receive via http request at a specified endpoint.

Through there we receive three kinds of messages: a click, an install, and an in-app event.

The output for those messages must be unique, reproducible, and reliable/durable. 

We must not lose a single message no matter what happens during the process

The result of processing those messages is two fold:
- external:  
    we must send information to three (or an arbitrary number) of networks (we will describe this information and networks later)  
    This is done through http requests. sadly there's no bulk upload, and the receivers may be a bit flimsy or could rate-limit our requests. We cannot lose a single valid message nevertheless.
    If we send a duplicate message, they will deduplicate them. it's better if we don't send duplicates, but in case of doubt, I'd rather send a message twice than risking not sending it at all.
- internal:  
    we keep a lot of data for analytics. for the platform performance and reliability analysis, for quality of the data streams, and the actual data we receive, so we can evaluate the performance of marketing campaigns, and maybe have some real time revenue analytics (or whatever we need the data for)

Processing the data has also several parts:

1. attributing clicks to installs (and viceversa):
    this one is quite tricky, as there's no way to be 100% sure if the matches are correct or not. there's going to be a lot of discussion, analysis, and guessing.
    my first naive idea is to have some sort of 'filtering' mechanism to weed out the 'impossible' matches (an ios device with an android click, for example), and then use part of the 'maybe' signals to pick from the candidates. we will see about that
2. matching in-app events with the tandem click-install (and viceversa):
    when an in-app event reaches the platform, and there's an attributed web install (from the tandem), we may need to send messages to the networks. some of them immediately, some of them after a while.  
    the information we send (if we send it) depends on the type of in-app event we receive.
    we will define this more precisely later


# 2. Decomposition

From the description, it is clear that we need multiple components:

- An ingest component: it will receive the messages. it is quite critical: if this part doesn't work, there's going to be data loss.
- The matching component: it is responsible of looking at clicks and installs, and decide which of them belong together.
- The conversions producer: whenever there's a combination of click<->install<->in-app-event it must decide what we should notify and when.
- The fanout component: This one takes the information from the conversions, and delivers the messages (in a timely manner) to the networks, adapted to the specific format and needs of each of them. There's a sub-decomposition to do here:
    - this component is acting both as a 'scheduler' and also as an aggregator of the actual 'concrete-senders' of all the networks.
    - we want each network to be independent, so outages and failures in individual networks don't have a big blast radius.

In this specific case, we are also particularly interested in the communication between all of them, and the data persistance layer, as we want the platform to be robust and survive different kinds and levels of outages along the way.

- There's going to be a direct storage for the messages as they are received, to store them raw (mostly)
- There's going to be a channel between the ingest and the consumers for matching/conversions. This channel must be able to withstand (for a period of time) backpressure against the consumers, and must not lose the messages it contains in case of crash/failure.
- There's going to be an independent channel from the fanout component to each of the networks dedicated senders.


# 3. The stack:

## Http API(s)

there's a lot of frameworks for this, but I find FastAPI a very good choice.  
It is actually, quite fast, very expressive, it has many integrations available, and is in general a good piece of software. Also, it's the one I've used the most.

It is not necessarily the fastest, but if we really (really) needed to go fast and we had the time for it, we could implement a very thin service in other languages (c/c++, rust...). I find it an overkill for this example project, specially because if we really needed to handle so much more traffic, this service can scale horizontally a lot.  

## Communication channels

As soon as we need to decouple producing and consuming messages, we're most likely talking about queues.  
The main contenders here are:
- rabbitmq:
    - it provides in one go durable queues, native retry/backoff/dlq, and scalability
    - it allows for a message to be held while it is processed, and re-queue it if there's no confirmation it went through
    - easy to set up
    - unless we go for very (very) heavy loads, it will hold
- redis
    - it provides streams that allows redelivery of stuck messages as well
    - it could take care of the delayed messages better than rabbit (if we put those there)
    - bad things: no native dlq included, durability needs some trade-offs, it works but it is not designed for this specific workload.
- SQS (or similar)
    - it provides native dlq, practically limitless scaling, and everything
    - the retry is a bit less automatic than with rabbit
    - we would need to have specific aws infrastructure for this
- kafka
    - it provides partitioning, crazy performance, simple horizontal scaling, native replayability...
    - but most of the actual strengths of kafka are wasted here, theres no native dlqs, or per-message ack/redelivery, and it is quite heavy. it is an overkill for this project

I decided to go for rabbit, as it is quite easy to work with, has a good set of features and in general, fits well with the scale of the problem.

## Data Store

We need two things from data storage
- operations (queries for the business logic)
- analytics

And we need to think of a model that is able to scale up by 100-200x

Contenders:
- postgres
    - durable, concurrency-safe, provides locks, sharding, partitioning, read-replicas
    - low latency reads, indexability (forward and backward), easy joins, composite indices
    - powerful typing, rollup tables
    - cheaply testable with aiosqlite (similar interface)
    - easy integrations with everything else (from code to other dbs)
    - but it is not great at very big scans
- mongodb
    - would be great for evolving event shapes, probably
    - no migrations
    - like postgres, it has synchronous idempotency, sharding
    - but there's no joins. viable, but the strengths of mongo are not bottlenecks in the project. 
- bigquery
    - very good for analytics (and that's it)
    - no synchronous unique constraint, it can fail reading your own write
    - high latencies, no transactions or claims
    - needs cloud infrastructure
- clickhouse
    - very good for analytics, very fast queries (if the data model is well designed)
    - i've seen it take 60M messages per minute (sustained) without breaking a sweat
    - but it is difficult to operate, configure, setup, backup, etc.
    - it's not great for joins, and usually relies on eventual consistency for reads under heavy loads
- tinybird
    - I can provide additional notes on why/why not using tinybird during the interview if you're curious about it

Here the decision is a bit more nuanced, as the two use cases we have are quite different.  
Postgres is a great choice for the operations, but it is not the 'natural fit' for analytics.  
This can be alleviated by having dedicated read replicas, and continuous aggregates, but for scaling this up, I would go for either postgres + bigquery or (more likely) postgres + clickhouse.

In any case, if we want to be able to migrate parts of the store to clickhouse, we need to think of how we're storing the data already. The biggest pitfall to avoid is updates/merges.  
By having all the tables append-only(like event logs), we not only get clickhouse compatibility. we also get easier writes, replayability and traceability for all the changes.

## Consumers

Contenders:
- FastStream
    - it is async-native. Similar philosophy as FastAPI
    - compatible with rabbitmq (nack on error requeue, delivery limit dlq, quorum queues)
    - pydantic message validation included
    - it is a natural fit for the whole ecosystem
- raw aio-pika
    - async native, total control..
    - but you need to build everything from scratch. i would be reimplementing faststream
- Celery
    - an industry default, huge ecosystem. monitoring, autoscaling, routing...
    - but it is not async native, it is heavy in infra and config, manual message validation...
- Dramatiq
    - a more modern celery, but still not async native. smaller ecosystem


FastStream is, again, a natural fit for the project

## ORM and migrations

I could be writing SQL queries myself, but SQLAlchemy exists.  
It helps with testability, static analysis, and keeping everything together in one language.  

Also, Alembic for the migrations.

There are other options, but this is the one i feel more comfortable with

## Observability

All the app side is very open-telemetry friendly:
- FastAPI / uvicorn
- FastStream
- httpx
- SQLAlchemy
- asyncpg

they all are natively instrumentable with OTel

postgres and rabbit are also compatible via collector/config, and in case we went with clickhouse, it is natively compatible as well.
funnily, clickhouse would also be a very good OTel sink/store

## Orchestration

For simplicity, i went for docker compose.
For a production project i would have used kubernetes, probably.
We already have everything containerized, and it keeps you free from vendor locking.

The 'master' compose file is just an include of all the files in ./compose/

We can use profiles to enable or disable different parts of the infrastructure

# 4. Services

![Services](docs/services.png)


## Ingest
A FastAPI service with two endpoints:
- /health: the healthcheck. nothing fancy
- /ingest: where the events land

As part of its lifecycle, it uses lifespans to handle the database connection, and to idempotently create the queues in case they are missing in rabbit.

When a message is received, it is parsed for validation, stored raw in the db, and sent serialized to the corresponding ingest queue (one per event type)

It should be heavily replicated, as a failure in this service means we lose messages.

## Matcher + Conversions
FastStream consumer. it subscribes the three ingest queues

Uses lifespans to handle the db connection pool and ConversionPublisher

When a message arrives, it creates the fingerprint, does the candidate fetch, scores and writes an attribution verdict.
It also handles late-click attribution, and organic -> web flips

It holds the logic to create the events we send to the networks, and send them immediately

Failure policy: when theres an error, it NACKS triggering the redelivery of the message. If the service unexpectedly dies mid-operation, the queue will redeliver automatically

## Scheduler
It is conceptually an outbox
Periodically sweeps the database for scheduled messages that have not been registered as sent, and send them in batches

(If we were using k8s this would be a k8s cronjob + concurrency: forbid)

## Fanout
There's one worker service per network queue, specific and dedicated to that network.
It is another FastStream app that takes the 'common' message data and translates into each of the networks own dialects.
It implements retries for transient errors, backoff, it honors 429's retry-after,
and when it gives up on those, it requeues the message.
It can also send messages to the dlq directly, in case the error is non-transient.

The same failure policy as matcher: lease -> process -> ack / redelivery

## Postgres
The database we use for persistent storage.
It is just a single replica, as it is enough for this exercise.
But we can scale it up via sharding, and also have a separate read-replica for analytics (to either consult directly, or relay the information to clickhouse)

We will see about the tables later

## RabbitMQ

there are four separate rabbit services, for isolation: one for ingest, one for each network.

the ingest one has three separate queues, one for each event type.

all of them are durable quorum queues, so they could scale easily, and not lose a single message if they die

all of the queues come with an associated dlq as well, and a number of delivery attempts. once this number is reached, the message is sent to the dlq.

In case of ingest queue failure, as long as ingest keeps working, we could replay the failed messages (we store the raw values in the db) as soon as the service comes up again.

# 5. Data model and problem domain

All the data objects and database tables are derived from the fact that we need to represent:
- three input categories
- the relation one-to-one between them
- one output category
- and the transitions that determine if/when the delayed sends happen

## database tables
For that we have the following db tables:
- raw inputs (one per event type): they store everything as received. not the parsed version, so we don't discard extra fields (just in case we need them it happens and we need them in the future)
- fingerprints (one for click fingerprints, another for install fingerprints): those are the parsed and normalized match keys for clicks and installs. they are separate from the raw representations for simplicity, performance, and isolation/decoupling
- install attributions: the verdict for match candidates (pending / web / organic / ambiguous), with the "confidence" score. it is a many-to-many relation between click fingerprints and install fingerprints. it is order-independent, so late clicks are considered for reattribution
- scheduling related(scheduled conversions and scheduled send events): the scheduled conversions store the data to be sent, and the send events is an append only log that is used to determine which conversions are due to be sent

Everything except click_claims is append-only. That decision was discussed above: replayability,
traceability, easier writes, and compatibility with a columnar store later. click_claims is the one mutable table, and it only ever holds current (temporary) ownership

## attribution strategy
matching clicks and installs is probabilistic, and we don't have a 'correctness baseline'.
I've tried different approaches, exploring the data distributions, thinking of sensible heuristics, and sweeping parameter values (like confidence, or scoring weights)

### signals
the signals we have are as follows:
click:
- user agent
- timestamp
- hashed ip

install:
- os_version
- device_model
- platform
- ts
- ip

from the click's user agent we can extract a lot of information (I delegated the parsing of that information to an external python package):
- os version
- some sort of device model string

and also, we can discard bots right away.

### assumptions

for the attribution, I've assumed some conditions:
- one click can only be attributed to one install and viceversa
- click timestamp must preceede the install timestamp (independently of the 'arrived at' timestamp)
- the os has not been updated between click and install


### adaptations for data curation
and some adaptations:
- device models match on android, but not on iOS or samsung (the install has a marketing name like iPhone17ProMax, the UA has iPhone / iPhone18,2), so i added some 'translation rules' that allows us to map more accurately (or at all) the devices in clicks and installs.
- user agents for native ios apps don't send the ios version directly, but the darwin kernel version. so i have another mapping from darwin -> ios versions. the issue here is that only the major version is recoverable, but this is good enough for the scorer

all the values are normalized to lowercase and stripped for fingerprinting.


### attribution flow
the attribution flow can be triggered by either a click or an install, and is as follows:
1. an event arrives
2. lookup for match candidates, filtering by hard constraints (os major, brand, time window), and already matched events
3. score all the filtered candidates. if none -> organic.
4. select the best fits by threshold and margin. a clear best -> web
5. tiebreak by soft signals


### data analysis
here's a brief recap of my thoughts and findings:

A real ad click can drive at most one device, so a click must not credit several installs. 
Without this, popular fingerprints let one click win many installs, which inflates web attribution ~2x and forwards each falsely-web install's events to the networks
network dedupe (keyed on the in-app event, not the click) does not catch that.
I implemented a greedy first-claim-wins algorithm: the first install to settle web on a click claims it in the DB, and later installs can't reuse it.

This is a table with different windows for attribution, spanning from 30 minutes to 12 hours
it shows:
- the percentage of web, ambiguous and organic installs
- median winner delta t is the median time from click to install in attributed installs (in hours)
- click conversion is the percentage of clicks that were matched with an install


| window | web | ambiguous | organic | med winner Δt | click conv |
|--------|-----|-----------|---------|---------------|------------|
| 12h    | 14.2% | 29.2% | 56.6% | 0.40h | 52.5% |
| 8h     | 14.4% | 22.0% | 63.6% | 0.28h | 53.1% |
| 4h     | 14.2% | 16.1% | 69.6% | 0.20h | 52.7% |
| 3h     | 14.1% | 13.8% | 72.1% | 0.18h | 52.3% |
| 2h     | 13.8% | 10.6% | 75.6% | 0.15h | 51.0% |
| 1h     | 12.7% |  6.5% | 80.8% | 0.10h | 47.1% |
| 0.5h   | 11.4% |  3.5% | 85.0% | 0.06h | 42.3% |


And here we can see the mean candidates per install

| t (h) | mean candidates / install | mean candidates / install / hour |
|-------|---------------------------|------------------------|
| 0.25  | 0.289  | 1.155 |
| 0.5   | 0.534  | 1.068 |
| 1     | 1.030  | 1.030 |
| 2     | 1.995  | 0.998 |
| 4     | 3.798  | 0.950 |
| 8     | 6.908  | 0.863 |
| 12    | 9.738  | 0.812 |
| 24    | 19.889 | 0.821 |
| 72    | 59.128 | 0.821 |

The behavior is mostly linear in the far end of the distribution with about 0.8 randomly coincidental candidates per hour, with a higher candidate rate within the first half an hour.
This validates the intuitive idea that the installs happen close in time to the ad click.

I chose to have a cutoff window of 2h because of that, as the winning click median delta t is lower than 0.5h even for 12h of window.
Keeping a low window is beneficial for performance too.

This attribution model is debatable, and we can talk about this in the defense

## idempotency

one of the strong requirements for the data model is that the flow must be idempotent.
to achieve that, we need to ensure replayability and have deterministic and reproducible ids for the events we send.

the first entry point for idempotency is ingest. if a duplicate event is received, it is not saved into the database.

fingerprints use on conflict do nothing too, and attributions are deduplicated by comparing against the latest before appending, so no new verdict is written when winner is not changed.

then, whenever we detect a conversion and produce a message for the networks, the id for this conversion event is created so:
- it has a ULID shape
- the time part of the ULID is the timestamp of the in-app event that produced it
- the random bytes of the ULID are obtained by hashing together immutable fields from the event (event_id and conversion_type)
the reason for using ulids is that as a key, the lexicographic sorting gives you also time sorting, and indexing monotonically increasing indices is cheaper

the scheduler dedups on two levels:
- the table's primary key is the pair (source event, conversion type), so a redelivered event can't schedule the same send twice
- the sweep claims each due row with a row lock plus a short lease, so two sweeps running at once can't fire the same row.

finally, the networks are also an idempotency guarantee, as they implement deduplication on their own.

# 6. Reliability

The platform has been designed with one major directive in mind:
don't lose a single valid message, no matter what dies

every design choice below is driven by that.

## high availability, replication, and horizontal scaling

all services are ready for (or allow) HA, replication strategies, and horizontal scaling as means to increase the reliability (and as we will see in #7, the scalability)

## Ingestion
this is the most critical point of the architecture, as ingestion endpoint being down implies necessarily loss of data.

it is protected against queues being down by committing to the db first, and sending to the queues last

## Channels
as we saw before, the channels are durable quorum queues.
the quorum queues are fault-tolerant towards the nodes that are serving the queue.
if (n -1) / 2 nodes fail, no messages are lost.
the queues being durable means that even in case of total failure, the in-queue messages are persisted and automatically recovered on service restart.

all queues have associated dlqs, so poisoned messages or good ones during very long outages are parked there for human intervention instead of blocking the queue forever.

## At-least-once everywhere
all the consumers follow the lease -> process -> ack flow.
on error we nack and let rabbit redeliver.
on a crash, we don't ack, so rabbit redelivers too.

as the networks themselves dedups the events, it is less harmful if something is sent twice, than if it is not sent at all.

## Blast radius reduction
with separate rabbits per network (and ingest) and dedicated workers per network queues, a network being down won't affect the others (nor ingest) and everything else keeps flowing.

## Scheduler and delayed events
delayed sends are an append-only event log, with an  outbox sweep, so a send that was missed for whatever reason, is picked up on the next sweep. delayed events may be late, but never lost.

## Hard recoveries
Even if queues were wiped by accident or catastrophic failure, as long as ingest and raw tables are up, there's full replayability.
nothing in the logic depends on the current date and time, and the duplicates are just undesirable, but not an issue. reprocessing the raw messages from the database from a bit before the outage would fix everything (it would just take some time)

# 7. Scalability

NOTE: during data analysis i found out the dataset's most congested minute had 12 requests.
this is 0.2 req/sec. the current design, in my laptop, is able to withstand sustained loads higher than 200 reqs/s
i'm guessing the dataset is a random subset of the actual data(?). otherwise, there's nothing else to do for the 100x
The following insights would be to improve performance by 100x for the current capacity, not the current load.


For a target of 100-200x, the only service that would actually need some improvements is the database.


## Ingest
Ingest is completely stateless, so it is trivial to scale horizontally and load balance.
in a production environment, i would add multi-az + multi-region to make sure it is able to keep up beyond single az network bandwidth limits, and even a total region failure.

## Consumers
Consumers are a bit more stateful, but with the reliability strategies explained before, we can also assume it is safe for them to be scaled up arbitrarily

## Queues
rabbit instances are stateful, but the quorum queues provide the scalability we need

## Postgres
the database would be the actual bottleneck.
as we discussed before, we could add some partitioning and sharding strategies, so we scale horizontally.
we could also implement CQRS and have the read queries go into dedicated read-only replicas (we can have as many of those as we need), and only use the write node when we need to claim or insert

finally, for analytics, i would move to clickhouse

# 8. Benchmarking & Stress Testing
the load script provided by the task is useful for correctness tests, but it falls short for stress testing.

for this reason, i've created a new script, async native and with parallel execution to blast the platform as hard as we want, and put it in a container so it can directly access the compose dns, and internal ports.

all the numbers i'll show are for my current setup. running in other hardware and conditions would require to profile and baseline again

## Test ingest layer
### ingest api
setup:
- bring up the ingest api (1 instance) and broker, and the database services. 
- saturate load with n blast containers (in my case 2)
- bring up another ingest api service for a total of 2.
- run with the same number of blast containers
- check the load of each ingest api service is not even close to 100%

results:

| | 1 api | 2 api replicas |
| --- | --- | ---|
| blast | (2 gen cores) ~40% (throttled) | 200% pegged, running free |
| api-1 | 104% (the wall) | 31-41% |
| api-2 | - | 54-55% |
| postgres | ~33% | 10-15% |
| rabbitmq | ~13% | 14% … 468% spike |

### rabbitmq persistence
setup:
- send some messages to the queues (no consumers)
- check the number of messages in each queue
- sigkill the process
- bring the broker up again
- check the number of messages in each queue, and assert they are the same

| queue | before | after |
| --- | --- |--- |
| ingest.clicks | 1,948 | 1,948 |
| ingest.events | 9,033 | 9,033 |
| ingest.installs | 14,799 | 14,799 |
| total | 25,780 | 25,780 |

# 9. What's missing

## infrastructure
I didn't implement any part of the telemetry, read replicas or sharding for the database, general monitoring, analytics, dashboards, security in general
but I think this subset of features covers the scope of the task. otherwise this would be a full project and would take weeks.

## testing
I've shown the basic recovery mechanisms work for workers and queues, and proved the scalability of the ingest api, but there's so much to cover:
- scale in and out for queues
- partial outages of queues
- same tests for workers but for each of the networks

## data analysis for attribution
The modelling of data for attribution, and the analysis has been rushed, and honestly, I'm not an expert on this kind of data. What I've done is what I thought made sense, but I'm sure there's a lot more to it than what I've checked. I must admit it was fun, though.

Regarding the correctness of the data, the approach is very different if we're aiming for real time statistics or eventual consistency and global optimal attributions before sending data to the networks. This is important, as we cannot un-send already accepted conversions. So everything comes back again to what we want to avoid harder: false positives or false negatives