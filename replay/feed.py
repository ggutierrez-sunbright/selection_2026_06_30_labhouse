#!/usr/bin/env python3
"""
Replay harness — turns the static CSVs into a realistic event stream.

It reads clicks.csv, installs.csv and in_app_events.csv, merges them into one
chronological stream, then emits each record to YOUR ingestion endpoint at a
configurable rate. It can also inject the messiness that production has:
duplicates, out-of-order delivery, and clicks that arrive after their install.

Each emitted record is a JSON object with a "type" field:

  {"type":"click",   "click_id":..., "ts":..., "campaign_id":..., "ip":...,
                     "user_agent":...}
  {"type":"install", "install_id":..., "device_id":..., "ts":..., "ip":...,
                     "device_model":..., "os_version":..., "platform":...}
  {"type":"event",   "event_id":..., "device_id":..., "event_name":..., "ts":...,
                     "revenue":..., "currency":..., "properties":...}

Output modes
------------
--target http://localhost:9000/ingest   POST one JSON record per request
--stdout                                 write newline-delimited JSON to stdout
                                         (pipe into your own consumer)

Examples
--------
  # mild stream, 50 rec/s, to an HTTP ingest endpoint
  python3 feed.py --data-dir ../data --target http://localhost:9000/ingest

  # harsh: 500 rec/s, 10% duplicates, reordered, 15% late clicks
  python3 feed.py --data-dir ../data --target http://localhost:9000/ingest \
      --rate 500 --duplicate-rate 0.10 --out-of-order 30 --late-clicks 0.15

  # no HTTP — just emit the stream so you can see it
  python3 feed.py --data-dir ../data --stdout --rate 0
"""
import argparse
import csv
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request

TYPES = ("click", "install", "event")


def load_csv(path, rec_type):
    rows = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            row["type"] = rec_type
            rows.append(row)
    return rows


def build_stream(data_dir):
    clicks = load_csv(os.path.join(data_dir, "clicks.csv"), "click")
    installs = load_csv(os.path.join(data_dir, "installs.csv"), "install")
    events = load_csv(os.path.join(data_dir, "in_app_events.csv"), "event")
    stream = clicks + installs + events
    # Natural order = by timestamp. (Lexicographic works for ISO-8601 UTC.)
    stream.sort(key=lambda r: r.get("ts", ""))
    return stream, len(clicks), len(installs), len(events)


def apply_late_clicks(stream, fraction):
    """Move a fraction of click records to a random later position in the stream."""
    if fraction <= 0:
        return stream
    idxs = [i for i, r in enumerate(stream) if r["type"] == "click"]
    random.shuffle(idxs)
    to_delay = set(idxs[: int(len(idxs) * fraction)])
    kept = [r for i, r in enumerate(stream) if i not in to_delay]
    delayed = [stream[i] for i in sorted(to_delay)]
    for rec in delayed:
        pos = random.randint(len(kept) // 2, len(kept))
        kept.insert(pos, rec)
    return kept


def apply_out_of_order(stream, jitter):
    """Locally shuffle the stream by moving each record up to `jitter` slots."""
    if jitter <= 0:
        return stream
    indexed = list(enumerate(stream))
    indexed.sort(key=lambda p: p[0] + random.uniform(-jitter, jitter))
    return [r for _, r in indexed]


def apply_duplicates(stream, rate):
    """Insert an immediate or near-future copy of a fraction of records."""
    if rate <= 0:
        return stream
    out = []
    for rec in stream:
        out.append(rec)
        if random.random() < rate:
            offset = random.randint(0, 5)
            out.append(("__dup__", offset, rec))
    # Resolve deferred dup markers into real records at the chosen offset.
    resolved = []
    pending = []
    for item in out:
        if isinstance(item, tuple):
            pending.append([item[1], item[2]])  # [remaining_offset, record]
            continue
        resolved.append(item)
        for p in pending:
            p[0] -= 1
        ready = [p[1] for p in pending if p[0] <= 0]
        pending = [p for p in pending if p[0] > 0]
        resolved.extend(ready)
    resolved.extend(p[1] for p in pending)
    return resolved


def emit_http(target, rec, timeout, retries):
    data = json.dumps(rec).encode()
    req = urllib.request.Request(target, data=data,
                                 headers={"Content-Type": "application/json"})
    # The harness is at-least-once: it retries transient errors, which is exactly
    # why YOUR system must be idempotent on ingest.
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp.read()
                return resp.status, False
        except urllib.error.HTTPError as e:
            if 500 <= e.code < 600 and attempt < retries:
                time.sleep(0.2 * (attempt + 1))
                continue
            return e.code, attempt > 0
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt < retries:
                time.sleep(0.2 * (attempt + 1))
                continue
            return None, attempt > 0
    return None, True


def main():
    ap = argparse.ArgumentParser(description="Replay CSVs as an event stream.")
    ap.add_argument("--data-dir", default="../data", help="dir with the 3 CSVs")
    ap.add_argument("--target", help="HTTP endpoint to POST each record to")
    ap.add_argument("--stdout", action="store_true", help="emit NDJSON to stdout")
    ap.add_argument("--rate", type=float, default=50,
                    help="records/sec (0 = as fast as possible)")
    ap.add_argument("--duplicate-rate", type=float, default=0.0,
                    help="fraction of records re-emitted (0..1)")
    ap.add_argument("--out-of-order", type=int, default=0,
                    help="reorder jitter in stream slots (0 = strict order)")
    ap.add_argument("--late-clicks", type=float, default=0.0,
                    help="fraction of clicks delivered after their install (0..1)")
    ap.add_argument("--limit", type=int, default=0, help="stop after N records")
    ap.add_argument("--seed", type=int, default=1234, help="RNG seed (reproducible)")
    ap.add_argument("--timeout", type=float, default=5.0, help="per-POST timeout (s)")
    ap.add_argument("--retries", type=int, default=3, help="POST retries on failure")
    args = ap.parse_args()

    if not args.target and not args.stdout:
        ap.error("choose an output: --target URL or --stdout")

    random.seed(args.seed)
    stream, nc, ni, ne = build_stream(args.data_dir)
    stream = apply_late_clicks(stream, args.late_clicks)
    stream = apply_out_of_order(stream, args.out_of_order)
    stream = apply_duplicates(stream, args.duplicate_rate)
    if args.limit:
        stream = stream[: args.limit]

    sys.stderr.write(
        "[feed] %d clicks + %d installs + %d events -> %d records to emit "
        "(rate=%s/s, dup=%.0f%%, ooo=%d, late=%.0f%%)\n"
        % (nc, ni, ne, len(stream), args.rate or "max",
           args.duplicate_rate * 100, args.out_of_order, args.late_clicks * 100))

    interval = 1.0 / args.rate if args.rate > 0 else 0.0
    sent = ok = dup_sent = errors = 0
    start = time.time()
    next_t = start
    for rec in stream:
        payload = {k: v for k, v in rec.items()}
        if args.stdout:
            sys.stdout.write(json.dumps(payload) + "\n")
            ok += 1
        else:
            status, retried = emit_http(args.target, payload, args.timeout, args.retries)
            if status and 200 <= status < 300:
                ok += 1
            else:
                errors += 1
            if retried:
                dup_sent += 1
        sent += 1
        if interval:
            next_t += interval
            sleep = next_t - time.time()
            if sleep > 0:
                time.sleep(sleep)

    elapsed = time.time() - start
    sys.stderr.write(
        "[feed] done: sent=%d ok=%d errors=%d retried=%d in %.1fs (%.0f rec/s)\n"
        % (sent, ok, errors, dup_sent, elapsed, sent / elapsed if elapsed else 0))
    if args.stdout:
        sys.stdout.flush()


if __name__ == "__main__":
    main()
