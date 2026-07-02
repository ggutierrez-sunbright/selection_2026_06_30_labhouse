# Replay Harness

Turns the three CSVs into a single chronological event stream and feeds it to your
ingestion endpoint at a configurable rate — optionally with the messiness of
production (duplicates, reordering, late clicks).

This is how the "high ingest rate / no event loss / idempotent" requirements get
*exercised*. We grade with a harsher configuration than the defaults, so build for it.

## Run it

```bash
# stdlib only — no install needed
python3 feed.py --data-dir ../data --target http://localhost:9000/ingest

# just look at the stream
python3 feed.py --data-dir ../data --stdout --rate 0 | head
```

Each record is one JSON object with a `type` of `click`, `install`, or `event`
(see the field list at the top of `feed.py`). Your system must accept these,
in any order, possibly more than once.

## Output modes

- `--target URL` — POST one JSON record per request to your ingest endpoint.
- `--stdout` — write newline-delimited JSON to stdout (pipe into your own consumer).

## Flags

| Flag | Default | Meaning |
|------|---------|---------|
| `--rate` | `50` | records/sec (`0` = as fast as possible) |
| `--duplicate-rate` | `0.0` | fraction of records re-emitted (you must dedupe) |
| `--out-of-order` | `0` | reorder jitter in stream slots |
| `--late-clicks` | `0.0` | fraction of clicks delivered *after* their install |
| `--limit` | `0` | stop after N records |
| `--seed` | `1234` | RNG seed — runs are reproducible |
| `--retries` | `3` | the harness retries failed POSTs (at-least-once → you'll see dups) |

> The harness retries on transient errors, so a flaky ingest endpoint will receive
> duplicate records. That is intentional: your ingestion must be idempotent.
