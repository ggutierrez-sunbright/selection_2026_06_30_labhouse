# Mock Ad-Network API (3 networks)

Your forwarding targets: **`meta`**, **`tiktok`**, **`google`** — three independent,
intentionally unreliable downstreams behind one server. Each has its own token, rate limit,
failure profile, and dedupe ledger, and any one can be fully **down**.

## Run it

```bash
docker compose up mock-adnetwork          # from candidate/
# or:
python3 server.py                          # stdlib only, listens on :8080
```

## Contract

```
POST /networks/<net>/events                # net = meta | tiktok | google
  Authorization: Bearer <that network's token>   # required
  Content-Type: application/json
  { "event_id": "<stable id>", ... your per-network payload ... }   # event_id required

  -> 200 {"status":"accepted","duplicate":false|true,"network":"<net>"}
  -> 400 missing event_id / invalid JSON
  -> 401 bad auth (wrong token for this network)
  -> 429 rate limited (honor Retry-After)
  -> 500 / 503 transient failure
  -> 503 {"error":"network_down"}  if this network is configured DOWN
  -> hangs ("timeout") on a small fraction of requests
```

Default tokens: `meta-token`, `tiktok-token`, `google-token`.

### Dedupe (just like a real ad network)

Each network deduplicates on the conversion's **`event_id`** — exactly like Meta CAPI /
TikTok Events API. The first time a network sees an `event_id` it stores the event; every
later request with the same `event_id` is ignored (`duplicate: true`, still 200). So you
don't build your own dedupe — just send each conversion with a **stable** `event_id` and
retries/replays collapse to one. Dedupe is **per network** (the same `event_id` to `meta`
and `google` is recorded once at each) and lasts the life of the process.

## Inspect

```
GET /networks/<net>/received   # one network's deduped ledger
GET /networks/<net>/stats      # one network's counters
GET /received                  # {"meta":[...],"tiktok":[...],"google":[...]}
GET /stats                     # {"meta":{...}, ...}
```

## Configuration (env vars)

Per network, with `NET_<NET>_<FIELD>` (e.g. `NET_GOOGLE_DOWN=1`, `NET_META_RPS=20`):

| Field | meta | tiktok | google | Meaning |
|-------|------|--------|--------|---------|
| `TOKEN` | meta-token | tiktok-token | google-token | bearer token |
| `RPS` | 50 | 50 | 30 | hard request/sec cap |
| `F429` | .05 | .05 | .08 | random throttle prob |
| `F5XX` | .05 | .05 | .05 | random 5xx prob |
| `FTIMEOUT` | .02 | .02 | .02 | random hang prob |
| `DOWN` | 0 | 0 | 0 | `1` = always 503 |

Global: `MOCK_PORT` (8080), `ADMIN_TOKEN` (admin-token, for `POST /reset`),
`TIMEOUT_SLEEP_SECS` (10), `RETRY_AFTER_SECS` (1), `DISABLE_CHAOS` (`1` to silence random failures).

> Develop with `DISABLE_CHAOS=1`. Then turn chaos on, and try `NET_GOOGLE_DOWN=1` to prove
> delivery to `meta` and `tiktok` keeps flowing while `google` is unavailable.
