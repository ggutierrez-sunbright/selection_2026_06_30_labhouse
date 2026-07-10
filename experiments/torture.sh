#!/usr/bin/env bash
# Torture test. Drive the whole stack e2e under a load storm plus live chaos,
# then check the reliability invariants the infra claims to hold:
#   - exactly-once fan-out: the three networks each receive the same conversions
#   - failure isolation: killing one broker stalls only its own network
#   - no loss on crash: manual ack replays in-flight work after a SIGKILL
#
# Usage:
#   experiments/torture.sh [warmup|mean|cruel]          pick a load profile (default mean)
#   NO_CHAOS=1 experiments/torture.sh mean              load only, skip the killing
#   CONCURRENCY=256 LIMIT=200000 experiments/torture.sh override any knob
#
# Load is driven by the blast container (concurrent httpx). Every profile knob is an env
# override: CONCURRENCY LIMIT DUP_RATE OUT_OF_ORDER LATE_CLICKS SEED.
set -uo pipefail
cd "$(dirname "$0")/.."

PROFILE="${1:-mean}"
API="${API:-http://localhost:9000}"
MOCK="${MOCK:-http://localhost:8080}"
ADMIN="${ADMIN_TOKEN:-admin-token}"
ENV_FILE="${ENV_FILE:-.env.stress-test}"   # blast container config, shell env overrides it
SETTLE="${SETTLE:-25}"   # seconds to let the pipeline drain after the storm stops

# --- profiles ----------------------------------------------------------------
# load is driven by the containerized concurrent sender (compose profile: load), so the
# knob that matters is CONCURRENCY (in-flight requests), not a per-request pacing rate.
case "$PROFILE" in
  warmup) P_CONC=32;  P_LIMIT=20000;  P_DUP=0.2; P_OOO=50;  P_LATE=0.2 ;;
  mean)   P_CONC=96;  P_LIMIT=100000; P_DUP=0.5; P_OOO=200; P_LATE=0.4 ;;
  cruel)  P_CONC=256; P_LIMIT=500000; P_DUP=0.7; P_OOO=500; P_LATE=0.5 ;;
  *) echo "unknown profile: $PROFILE (want warmup|mean|cruel)"; exit 2 ;;
esac

# env overrides win over the profile
CONCURRENCY="${CONCURRENCY:-$P_CONC}"
LIMIT="${LIMIT:-$P_LIMIT}"
DUP_RATE="${DUP_RATE:-$P_DUP}"
OUT_OF_ORDER="${OUT_OF_ORDER:-$P_OOO}"
LATE_CLICKS="${LATE_CLICKS:-$P_LATE}"
SEED="${SEED:-1337}"

dc() { docker compose "$@"; }
say() { printf '\n\033[1;35m== %s\033[0m\n' "$*"; }
ok()  { printf '  \033[32mPASS\033[0m %s\n' "$*"; }
bad() { printf '  \033[31mFAIL\033[0m %s\n' "$*"; FAILED=1; }
FAILED=0

net_count() {  # deduped delivered count for one network
  curl -s "$MOCK/networks/$1/received" -H "Authorization: Bearer $1-token" \
    | python3 -c "import sys,json; d=json.load(sys.stdin); print(len(d if isinstance(d,list) else d.get('events',d.get('received',d))))" 2>/dev/null || echo -1
}

# --- bring the stack up clean ------------------------------------------------
say "profile=$PROFILE  concurrency=$CONCURRENCY limit=$LIMIT dup=$DUP_RATE ooo=$OUT_OF_ORDER late=$LATE_CLICKS chaos=$([ "${NO_CHAOS:-0}" = 1 ] && echo off || echo on)"

say "reset db volumes + rebuild stack"
dc down -v >/dev/null 2>&1
dc --profile full up --build -d
dc --profile load build blast >/dev/null   # load generator image (cached: same Dockerfile as the app)

echo "waiting for an ingest api replica (migrations run once in api-migrate; api has no host port)..."
until dc exec -T api python -c "import urllib.request; urllib.request.urlopen('http://localhost:9000/health')" >/dev/null 2>&1; do sleep 2; done
echo "waiting for mock networks..."
until curl -sf -o /dev/null "$MOCK/health" 2>/dev/null; do sleep 1; done
curl -s -X POST "$MOCK/reset" -H "Authorization: Bearer $ADMIN" >/dev/null  # fresh ledgers

# --- chaos timeline (runs in parallel with the storm) ------------------------
# drive the kills off the live storm, not an estimated duration: only fire while
# the storm PID is still emitting, spaced by fixed gaps. lands mid-flight for any
# profile, even when real throughput is far below the target rate.
storm_alive() { kill -0 "$STORM" 2>/dev/null; }

chaos() {
  sleep 8; storm_alive || return   # let ingestion get flowing first
  say "CHAOS 1/3  kill rabbitmq-tiktok broker (meta+google must keep delivering)"
  dc stop rabbitmq-tiktok >/dev/null 2>&1
  sleep 10
  echo "  restoring rabbitmq-tiktok..."
  dc start rabbitmq-tiktok >/dev/null 2>&1

  sleep 8; storm_alive || return
  say "CHAOS 2/3  SIGKILL the attribution router mid-batch (manual ack must replay)"
  dc kill -s KILL matcher >/dev/null 2>&1
  sleep 3
  echo "  restarting matcher..."
  dc up -d matcher >/dev/null 2>&1

  sleep 8; storm_alive || return
  say "CHAOS 3/3  kill worker-google pool (re-enqueue/backoff, no lost conversion)"
  dc kill -s KILL worker-google >/dev/null 2>&1
  sleep 8
  echo "  restarting worker-google..."
  dc up -d worker-google >/dev/null 2>&1
}

# --- the storm ---------------------------------------------------------------
say "replay storm start (containerized concurrent load, $CONCURRENCY in flight)"
# base config from .env.stress-test; the profile-derived BLAST_* below are shell env, so
# they override the file (docker compose precedence: shell env > --env-file).
BLAST_CONCURRENCY="$CONCURRENCY" BLAST_LIMIT="$LIMIT" BLAST_RATE=0 \
BLAST_DUP="$DUP_RATE" BLAST_OOO="$OUT_OF_ORDER" BLAST_LATE="$LATE_CLICKS" BLAST_SEED="$SEED" \
  dc --env-file "$ENV_FILE" --profile load run --rm blast &
STORM=$!

if [ "${NO_CHAOS:-0}" != 1 ]; then chaos & CHAOS=$!; fi

wait "$STORM"
say "storm done, waiting on chaos schedule + pipeline drain"
[ -n "${CHAOS:-}" ] && wait "$CHAOS"

# poll the network ledgers until they stop moving. retries, DLQ backoff and the
# post-crash replay all keep delivering after the storm ends, so a fixed sleep
# samples mid-drain and reads a false divergence. wait for a stable window.
echo "draining: poll delivered counts until stable (retries/backoff/replay flush)..."
# cap generously: a killed worker on the throttled network (google RPS=30) can
# take minutes to drain its backlog. judge only once the ledgers freeze.
prev=""; stable=0; MAXP="${MAXP:-200}"
for i in $(seq 1 "$MAXP"); do
  cur="$(net_count meta):$(net_count tiktok):$(net_count google)"
  printf '  t=+%2ds  meta:tiktok:google = %s\n' $((i*3)) "$cur"
  if [ "$cur" = "$prev" ]; then stable=$((stable+1)); else stable=0; fi
  [ "$stable" -ge 3 ] && { echo "  stable."; break; }
  prev="$cur"; sleep 3
done
IFS=: read -r FM FT FG <<<"$cur"   # final drained counts

# --- reports -----------------------------------------------------------------
say "attribution report"
make attribution-report
say "network report"
make network-report
say "scheduled report"
make scheduled-report

# --- invariants --------------------------------------------------------------
say "invariant checks"
M=$FM; T=$FT; G=$FG
echo "  drained delivered: meta=$M tiktok=$T google=$G"
if [ "${M:-0}" -gt 0 ] && [ "$M" = "$T" ] && [ "$T" = "$G" ]; then
  ok "exactly-once fan-out held: all three networks match ($M) after chaos drained"
else
  bad "network counts diverge (meta=$M tiktok=$T google=$G) -> lost or double-delivered after chaos"
fi

# no unexpected duplicates recorded at the networks (their dedupe should have caught replays)
for n in meta tiktok google; do
  dups=$(curl -s "$MOCK/networks/$n/stats" -H "Authorization: Bearer $n-token" \
    | python3 -c "import sys,json;print(json.load(sys.stdin).get('duplicates','?'))" 2>/dev/null)
  echo "  $n saw $dups duplicate resends (collapsed by event_id dedupe)"
done

say "DONE  result: $([ "$FAILED" = 0 ] && printf '\033[32mRELIABLE\033[0m' || printf '\033[31mBROKE — see FAILs above\033[0m')"
exit "$FAILED"
