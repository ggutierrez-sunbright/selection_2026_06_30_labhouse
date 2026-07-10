#!/usr/bin/env python3
"""Concurrent replay. Same stream as feed.py, but sent over a keep-alive httpx pool
with many requests in flight, so the ingest API is driven past the single-connection
ceiling feed.py hits.

feed.py is a closed-loop single-connection client: one request in flight, a new TCP
connection each time, throughput pinned at 1 / round-trip-latency (~85/s here). That
measures the client, not the API. blast.py keeps N connections open and N requests in
flight, so aggregate throughput scales with concurrency until Postgres or the broker
saturate, which is the thing worth stressing.

It reuses feed.py's stream builders verbatim (same dedupe, reordering and late-click
injection), so the only axis that changes is how the records are put on the wire.

  python3 replay/blast.py --data-dir data --target http://localhost:9000/ingest \
    --concurrency 64 --limit 100000 --duplicate-rate 0.3 --out-of-order 200 --late-clicks 0.3

--rate caps the aggregate dispatch rate (0 = as fast as the pool drains). --concurrency
caps how many requests are in flight at once. Records are dispatched in stream order;
they complete out of order, which is extra reordering the pipeline must tolerate anyway.
"""
import argparse
import asyncio
import json
import multiprocessing as mp
import random
import sys
import time

import httpx

from feed import apply_duplicates, apply_late_clicks, apply_out_of_order, build_stream


async def send_one(client, target, rec, timeout, retries, stats):
    """POST one record with the same at-least-once retry policy as feed.emit_http:
    retry 5xx and transport errors with linear backoff, give up after `retries`."""
    data = json.dumps(rec)
    for attempt in range(retries + 1):
        try:
            resp = await client.post(target, content=data,
                                     headers={"Content-Type": "application/json"},
                                     timeout=timeout)
            if 200 <= resp.status_code < 300:
                stats["ok"] += 1
                if attempt:
                    stats["retried"] += 1
                return
            if 500 <= resp.status_code < 600 and attempt < retries:
                await asyncio.sleep(0.2 * (attempt + 1))
                continue
            stats["errors"] += 1
            if attempt:
                stats["retried"] += 1
            return
        except (httpx.TransportError, httpx.TimeoutException):
            if attempt < retries:
                await asyncio.sleep(0.2 * (attempt + 1))
                continue
            stats["errors"] += 1
            stats["retried"] += 1
            return


async def worker(name, queue, client, target, timeout, retries, stats):
    while True:
        rec = await queue.get()
        if rec is None:          # shutdown sentinel
            queue.task_done()
            return
        await send_one(client, target, rec, timeout, retries, stats)
        stats["sent"] += 1
        queue.task_done()


async def dispatch(stream, target, concurrency, rate, timeout, retries):
    """Feed the stream through a bounded pool of workers, in dispatch order, honoring an
    optional aggregate rate cap. Returns the stats dict."""
    stats = {"sent": 0, "ok": 0, "errors": 0, "retried": 0}
    # bound the queue so a rate=0 run doesn't buffer the whole stream in memory.
    queue: asyncio.Queue = asyncio.Queue(maxsize=concurrency * 4)
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)

    async with httpx.AsyncClient(limits=limits) as client:
        workers = [asyncio.create_task(
            worker(f"w{i}", queue, client, target, timeout, retries, stats))
            for i in range(concurrency)]

        interval = 1.0 / rate if rate > 0 else 0.0
        next_t = time.time()
        for rec in stream:
            await queue.put(rec)
            if interval:
                next_t += interval
                delay = next_t - time.time()
                if delay > 0:
                    await asyncio.sleep(delay)

        await queue.join()                 # all records processed
        for _ in workers:
            await queue.put(None)           # stop each worker
        await asyncio.gather(*workers)
    return stats


def build(args):
    stream, nc, ni, ne = build_stream(args.data_dir)
    stream = apply_late_clicks(stream, args.late_clicks)
    stream = apply_out_of_order(stream, args.out_of_order)
    stream = apply_duplicates(stream, args.duplicate_rate)
    if args.limit:
        if stream and args.limit > len(stream):
            # tile the stream up to the requested volume. repeats carry the same event_id,
            # so the api dedupes the insert but still runs the full request + publish path.
            reps = -(-args.limit // len(stream))  # ceil division
            stream = (stream * reps)[: args.limit]
        else:
            stream = stream[: args.limit]
    return stream, nc, ni, ne


# set in the parent before forking; workers read their shard from it copy-on-write, so the
# stream is built once and never pickled across the process boundary. this needs a real fork:
# python 3.14 defaults to forkserver on linux, where the child re-imports the module and would
# see an EMPTY _STREAM. force a fork context so children inherit the built stream in memory.
_STREAM: list = []
_FORK = mp.get_context("fork")


def _shard_worker(index, processes, target, concurrency, rate, timeout, retries, result_q):
    shard = _STREAM[index::processes]                       # disjoint slice, no overlap
    per_rate = rate / processes if rate > 0 else 0          # split an aggregate cap evenly
    stats = asyncio.run(dispatch(shard, target, concurrency, per_rate, timeout, retries))
    result_q.put(stats)


def main():
    ap = argparse.ArgumentParser(description="Concurrent CSV replay over httpx.")
    ap.add_argument("--data-dir", default="../data", help="dir with the 3 CSVs")
    ap.add_argument("--target", required=True, help="HTTP endpoint to POST each record to")
    ap.add_argument("--processes", type=int, default=1,
                    help="parallel sender processes, one event loop each (spread over cores)")
    ap.add_argument("--concurrency", type=int, default=64,
                    help="requests in flight at once, PER process")
    ap.add_argument("--rate", type=float, default=0,
                    help="aggregate records/sec cap across all processes (0 = max)")
    ap.add_argument("--duplicate-rate", type=float, default=0.0, help="fraction re-emitted (0..1)")
    ap.add_argument("--out-of-order", type=int, default=0, help="reorder jitter in stream slots")
    ap.add_argument("--late-clicks", type=float, default=0.0,
                    help="fraction of clicks delivered after their install (0..1)")
    ap.add_argument("--limit", type=int, default=0, help="stop after N records")
    ap.add_argument("--seed", type=int, default=1234, help="RNG seed (reproducible)")
    ap.add_argument("--timeout", type=float, default=5.0, help="per-POST timeout (s)")
    ap.add_argument("--retries", type=int, default=3, help="POST retries on failure")
    args = ap.parse_args()

    random.seed(args.seed)
    global _STREAM
    _STREAM, nc, ni, ne = build(args)
    procs = max(1, args.processes)
    sys.stderr.write(
        "[blast] %d clicks + %d installs + %d events -> %d records "
        "(processes=%d, concurrency=%d/proc, rate=%s/s, dup=%.0f%%, ooo=%d, late=%.0f%%)\n"
        % (nc, ni, ne, len(_STREAM), procs, args.concurrency, args.rate or "max",
           args.duplicate_rate * 100, args.out_of_order, args.late_clicks * 100))

    start = time.time()
    if procs == 1:
        total = asyncio.run(dispatch(_STREAM, args.target, args.concurrency,
                                     args.rate, args.timeout, args.retries))
    else:
        result_q: mp.Queue = _FORK.Queue()
        workers = [_FORK.Process(target=_shard_worker,
                                 args=(i, procs, args.target, args.concurrency,
                                       args.rate, args.timeout, args.retries, result_q))
                   for i in range(procs)]
        for w in workers:
            w.start()
        total = {"sent": 0, "ok": 0, "errors": 0, "retried": 0}
        for _ in workers:                       # drain the queue before join to avoid a deadlock
            for k, v in result_q.get().items():
                total[k] += v
        for w in workers:
            w.join()
    elapsed = time.time() - start

    sys.stderr.write(
        "[blast] done: sent=%d ok=%d errors=%d retried=%d in %.1fs (%.0f rec/s)\n"
        % (total["sent"], total["ok"], total["errors"], total["retried"],
           elapsed, total["sent"] / elapsed if elapsed else 0))


if __name__ == "__main__":
    main()
