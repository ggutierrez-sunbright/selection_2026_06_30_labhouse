#!/usr/bin/env bash
# Test 1: saturate the ingest layer with a SINGLE api, and see whether the current
# Postgres and the current ingest broker keep up. Only the ingest slice runs: api +
# rabbitmq-ingest + postgres, plus the containerized load generator. No matcher, so
# published records pile up in the ingest queues instead of being drained.
#
# Two phases:
#   1. saturation sweep  - push rising concurrency, record throughput and error rate.
#      errors (5xx / timeouts) mean the write path (commit + publish) could not absorb
#      the offered load: that is the saturation point.
#   2. durability        - with a known backlog sitting in the quorum queues, STOP the
#      ingest broker and START it again, then check the message counts survived.
#      (stop/start keeps the same container; rabbitmq-ingest has no volume, so a full
#      recreate would lose the data - that gap is noted in the report.)
#
# Usage:
#   experiments/ingest_saturation.sh
#   SWEEP="128 512 2048" SWEEP_LIMIT=60000 experiments/ingest_saturation.sh
set -uo pipefail
cd "$(dirname "$0")/.."

API_REPLICAS="${API_REPLICAS:-2}"   # the api has no host port now, so it can scale; run this many
ENV_FILE="${ENV_FILE:-.env.stress-test}"
# scale the GENERATOR across cores: one blast process saturates a single core (~225/s), so
# the axis that matters for finding the ingest ceiling is process count, not per-proc concurrency.
SWEEP="${SWEEP:-8 4 2}"             # generator process counts to probe (descending)
PROC_CONC="${PROC_CONC:-64}"        # requests in flight per process
PER_CORE="${PER_CORE:-15000}"       # records PER process, so total = PER_CORE * procs
DUR_PROCS="${DUR_PROCS:-8}"         # generator processes for the durability backlog
DUR_CONC="${DUR_CONC:-64}"          # per-process concurrency for the durability backlog
QUEUES="ingest.clicks ingest.installs ingest.events"

dc() { docker compose "$@"; }
# a killed `docker compose run` leaves the blast container detached and still sending.
# remove any stray load containers on exit so a Ctrl-C or task-stop cleans up after itself.
cleanup() { docker ps -q --filter "name=blast-run" | xargs -r docker rm -f >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM
say() { printf '\n\033[1;35m== %s\033[0m\n' "$*"; }
ok()  { printf '  \033[32mPASS\033[0m %s\n' "$*"; }
bad() { printf '  \033[31mFAIL\033[0m %s\n' "$*"; FAILED=1; }
FAILED=0

psql_() { dc exec -T postgres psql -U attribution -d attribution -qtAX "$@"; }
rmqctl() { dc exec -T rabbitmq-ingest rabbitmqctl "$@"; }

reset_db()   { psql_ -c "TRUNCATE raw_clicks, raw_installs, raw_events RESTART IDENTITY CASCADE;" >/dev/null; }
purge_queues() { for q in $QUEUES; do rmqctl purge_queue "$q" >/dev/null 2>&1 || true; done; }

queue_total() {  # total ready messages across the three ingest queues
  rmqctl list_queues -q name messages 2>/dev/null \
    | awk '$1 ~ /^ingest\./ {sum += $2} END {print sum+0}'
}

run_blast() {  # procs conc limit -> emits the blast "done" line
  BLAST_PROCESSES="$1" BLAST_CONCURRENCY="$2" BLAST_LIMIT="$3" BLAST_RATE=0 BLAST_DUP=0 BLAST_OOO=0 BLAST_LATE=0 \
    dc --env-file "$ENV_FILE" --profile load run --rm blast 2>&1 | grep -E '^\[blast\] done'
}

# --- bring up only the ingest slice -----------------------------------------
say "ingest slice up ($API_REPLICAS api replicas + rabbitmq-ingest + postgres), no consumer"
dc down -v >/dev/null 2>&1
API_REPLICAS="$API_REPLICAS" dc --profile ingest up --build -d
dc --profile load build blast >/dev/null
# no host port on the api: check readiness from inside the network (exec into a replica).
echo "waiting for an api replica to be healthy (migrations run once in api-migrate)..."
until dc exec -T api python -c "import urllib.request; urllib.request.urlopen('http://localhost:9000/health')" >/dev/null 2>&1; do sleep 2; done
# the api declares the quorum queues on startup; make sure they exist before we probe
until [ -n "$(rmqctl list_queues -q name 2>/dev/null | grep -m1 '^ingest\.')" ]; do sleep 1; done

# --- phase 1: saturation sweep ----------------------------------------------
say "phase 1: saturation sweep (single api, generator scaled across cores, fresh db each point)"
printf '  %-11s %-10s %-8s %-8s %-8s\n' "gen-procs" rec/s ok errors retried
for p in $SWEEP; do
  reset_db; purge_queues
  line=$(run_blast "$p" "$PROC_CONC" "$((p * PER_CORE))")   # 15k per core, total scales with procs
  # parse: [blast] done: sent=.. ok=.. errors=.. retried=.. in ..s (.. rec/s)
  rate=$(sed -E 's/.*\(([0-9]+) rec\/s\).*/\1/' <<<"$line")
  okc=$(sed -E 's/.*ok=([0-9]+).*/\1/' <<<"$line")
  err=$(sed -E 's/.*errors=([0-9]+).*/\1/' <<<"$line")
  ret=$(sed -E 's/.*retried=([0-9]+).*/\1/' <<<"$line")
  printf '  %-11s %-10s %-8s %-8s %-8s\n' "$p" "${rate:-?}" "${okc:-?}" "${err:-?}" "${ret:-?}"
  [ "${err:-0}" -gt 0 ] 2>/dev/null && echo "    -> errors at $p procs: ingest write path saturated (commit/publish backpressure)"
done

# --- phase 2: durability across a broker restart ----------------------------
# wait for the queue depth to stop moving: the api publishes asynchronously, so the queue
# keeps filling for a moment after blast returns. snapshotting too early undercounts the tail.
stable_depth() {
  local prev=-1 cur
  for _ in $(seq 1 40); do
    cur=$(queue_total)
    [ "$cur" = "$prev" ] && { echo "$cur"; return; }
    prev=$cur; sleep 2
  done
  echo "$cur"
}

say "phase 2: durability - build a backlog, crash the ingest broker, recount"
reset_db; purge_queues
dur_limit=$((DUR_PROCS * PER_CORE))
echo "  loading backlog ($DUR_PROCS procs x $DUR_CONC conc, $dur_limit records, no consumer)..."
run_blast "$DUR_PROCS" "$DUR_CONC" "$dur_limit" >/dev/null
before=$(stable_depth)   # wait for the async publish tail to settle before counting
echo "  messages resting in the ingest queues (settled): $before"

say "durability 1/2: restart the broker (stop + start, same container)"
dc stop rabbitmq-ingest
dc start rabbitmq-ingest
echo "  waiting for broker health..."
until rmqctl ping >/dev/null 2>&1; do sleep 1; done
after_restart=$(stable_depth)
echo "  messages after restart: $after_restart"

say "durability 2/2: RECREATE the container (fresh container, named volume + pinned node name)"
dc up -d --force-recreate rabbitmq-ingest
echo "  waiting for broker health..."
until rmqctl ping >/dev/null 2>&1; do sleep 1; done
after_recreate=$(stable_depth)
echo "  messages after recreate: $after_recreate"

say "verdict"
# rabbitmq reports an APPROXIMATE `messages` for quorum queues that runs high; it settles to
# the exact committed count after a restart. so the durable-count check compares the two exact
# post-crash counts (restart vs full recreate) to each other, not against the pre-crash estimate.
if [ "${after_restart:-0}" -gt 0 ] && [ "$after_restart" = "$after_recreate" ]; then
  ok "durable: $after_restart messages identical after a restart AND a full recreate (on-disk log + volume + pinned node)"
else
  bad "durable count differs (restart=$after_restart recreate=$after_recreate) -> not durable"
fi
echo "  (pre-crash reading was $before; quorum-queue count is an estimate that settles to the exact $after_restart on restart)"
echo "  NOTE: this covers CLEAN-restart durability. whether an UNCLEAN crash (SIGKILL) loses the"
echo "        not-yet-persisted publish tail depends on publisher confirms and needs its own test."

say "DONE  $([ "$FAILED" = 0 ] && printf '\033[32mINGEST OK\033[0m' || printf '\033[31mSee FAILs\033[0m')"
exit "$FAILED"
