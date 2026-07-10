#!/usr/bin/env bash
# Test: a dying worker must not change the app's output.
#
# The matcher is the stateful consumer (click<->install join, late-click re-attribution,
# fan-out). The delivery workers use the SAME mechanism (quorum queue + manual ack), so if
# the matcher survives crashes cleanly, they do too.
#
# Method: feed the SAME fixed input twice.
#   baseline - feed, let the matcher drain, snapshot which installs got decided.
#   chaos    - same input, but SIGKILL the matcher several times mid-drain (restart each),
#              then let it finish and snapshot again.
# A crash leaves in-flight messages unacked; they redeliver and get reprocessed.
#
# Invariant: NO WORK LOST. The verdict VALUES are deliberately NOT compared: the matcher
# consumes the three ingest queues concurrently, so the same input yields slightly different
# verdicts run-to-run even with zero crashes (verified separately). What must hold is that
# the same input is fully ingested, every install still settles to a decision (identical SET
# of decided installs), and nothing is stranded in a queue or dead-lettered.
set -uo pipefail
cd "$(dirname "$0")/.."

ENV_FILE="${ENV_FILE:-.env.stress-test}"
LIMIT="${LIMIT:-60000}"
PROCS="${PROCS:-2}"; CONC="${CONC:-64}"
KILLS="${KILLS:-4}"                 # times to SIGKILL the matcher during the chaos drain
SEED="${SEED:-4242}"                # same seed both runs => identical ingested input
DUP="${DUP:-0.1}"; OOO="${OOO:-200}"; LATE="${LATE:-0.3}"   # exercise re-attribution
QUEUES="ingest.clicks ingest.installs ingest.events"

dc() { docker compose "$@"; }
say() { printf '\n\033[1;35m== %s\033[0m\n' "$*"; }
ok()  { printf '  \033[32mPASS\033[0m %s\n' "$*"; }
bad() { printf '  \033[31mFAIL\033[0m %s\n' "$*"; FAILED=1; }
FAILED=0
cleanup() { docker ps -q --filter "name=blast-run" | xargs -r docker rm -f >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM

psql_() { dc exec -T postgres psql -U attribution -d attribution -qtAX "$@"; }
rmqctl() { dc exec -T rabbitmq-ingest rabbitmqctl "$@"; }

reset() {  # wipe app state + drop any leftover ingest backlog so each run starts clean
  psql_ -c "TRUNCATE raw_clicks, raw_installs, raw_events, install_attributions, \
            scheduled_conversions, scheduled_send_events RESTART IDENTITY CASCADE;" >/dev/null
  for q in $QUEUES; do rmqctl purge_queue "$q" >/dev/null 2>&1 || true; done
}

feed() {  # stream the fixed input through the api (blocks until the stream is sent)
  BLAST_PROCESSES="$PROCS" BLAST_CONCURRENCY="$CONC" BLAST_LIMIT="$LIMIT" BLAST_RATE=0 \
  BLAST_DUP="$DUP" BLAST_OOO="$OOO" BLAST_LATE="$LATE" BLAST_SEED="$SEED" \
    dc --env-file "$ENV_FILE" --profile load run --rm blast >/dev/null 2>&1
}

ingest_backlog() {  # ready + unacked across the three ingest queues
  rmqctl list_queues -q name messages messages_unacknowledged 2>/dev/null \
    | awk '$1 ~ /^ingest\./ {r += $2 + $3} END {print r+0}'
}

drain_wait() {  # block until the matcher has consumed everything and it stays at zero
  local prev=-1 stable=0 cur
  for _ in $(seq 1 150); do
    cur=$(ingest_backlog)
    if [ "$cur" = "0" ] && [ "$prev" = "0" ]; then stable=$((stable+1)); else stable=0; fi
    [ "$stable" -ge 3 ] && return 0
    prev=$cur; sleep 2
  done
}

# the no-loss invariant: the SET of installs that got a decision. this is deterministic
# (every ingested install is processed once and settles to a stored verdict), unlike the
# verdict VALUES, which wobble run-to-run because the matcher consumes the three ingest
# queues concurrently. crash-safety = no install dropped, not identical verdicts.
decided_set()   { psql_ -c "SELECT coalesce(md5(string_agg(install_id, ',' ORDER BY install_id)), 'EMPTY') \
                            FROM (SELECT DISTINCT install_id FROM install_attributions) t;"; }
decided_count() { psql_ -c "SELECT count(DISTINCT install_id) FROM install_attributions;"; }
dlq_total()     { rmqctl list_queues -q name messages 2>/dev/null | awk '$1 ~ /\.dlq$/ {s += $2} END {print s+0}'; }
verdict_dist()  { dc exec -T postgres psql -U attribution -d attribution -P pager=off \
  -c "SELECT verdict AS current_verdict, count(*) FROM (SELECT DISTINCT ON (install_id) verdict \
      FROM install_attributions ORDER BY install_id, id DESC) t GROUP BY verdict ORDER BY count DESC;"; }
raw_counts()    { psql_ -c "SELECT (SELECT count(*) FROM raw_clicks) || '/' || (SELECT count(*) FROM raw_installs) \
                            || '/' || (SELECT count(*) FROM raw_events);"; }

# --- bring up the ingest + matcher slice (no delivery workers) ---------------
say "up ingest + matcher slice (matcher consumes; no delivery workers/mock)"
dc down -v >/dev/null 2>&1
API_REPLICAS=1 dc --profile ingest --profile matcher up --build -d
dc --profile load build blast >/dev/null
echo "waiting for an api replica..."
until dc exec -T api python -c "import urllib.request; urllib.request.urlopen('http://localhost:9000/health')" >/dev/null 2>&1; do sleep 2; done
echo "waiting for the matcher to be running..."
until [ "$(dc ps -q matcher | xargs -r docker inspect -f '{{.State.Running}}' 2>/dev/null)" = "true" ]; do sleep 1; done
until [ -n "$(rmqctl list_queues -q name 2>/dev/null | grep -m1 '^ingest\.')" ]; do sleep 1; done
sleep 3  # let the matcher attach its subscribers

# --- baseline ----------------------------------------------------------------
say "baseline: feed fixed input, drain fully, no kills"
reset
feed
drain_wait
BASE_SET=$(decided_set); base_decided=$(decided_count); base_raw=$(raw_counts)
echo "  ingested raw (clicks/installs/events): $base_raw"
echo "  installs decided: $base_decided"
verdict_dist

# --- chaos -------------------------------------------------------------------
say "chaos: same input, SIGKILL the matcher $KILLS times mid-drain (restart each)"
reset
feed &                     # stream in the background so kills land while work is in flight
FEED=$!
for k in $(seq 1 "$KILLS"); do
  sleep 3
  echo "  kill $k/$KILLS: SIGKILL matcher (backlog now ~$(ingest_backlog))"
  dc kill -s KILL matcher >/dev/null 2>&1
  sleep 1
  dc start matcher >/dev/null 2>&1
done
wait "$FEED"
drain_wait
CHAOS_SET=$(decided_set); chaos_decided=$(decided_count); chaos_raw=$(raw_counts)
chaos_dlq=$(dlq_total); chaos_backlog=$(ingest_backlog)
echo "  ingested raw (clicks/installs/events): $chaos_raw"
echo "  installs decided: $chaos_decided"
echo "  ingest backlog left: $chaos_backlog   dead-lettered: $chaos_dlq"
verdict_dist

# --- verdict -----------------------------------------------------------------
# the matcher's verdict VALUES are not reproducible run-to-run (concurrent consumption of
# the three queues), so we do not assert on them. crash-safety is: no work lost - the same
# input is fully ingested, every install still settles to a decision, and nothing is stuck
# in the queues or dead-lettered.
say "verdict"
[ "$base_raw" = "$chaos_raw" ] && ok "identical input ingested both runs ($chaos_raw)" \
                               || bad "input differs (baseline=$base_raw chaos=$chaos_raw) - not comparable"
[ "${chaos_backlog:-1}" = "0" ] && ok "ingest queues fully drained (no message stranded)" \
                                || bad "ingest backlog left: $chaos_backlog (work stuck after crashes)"
[ "${chaos_dlq:-1}" = "0" ] && ok "nothing dead-lettered (crashes redeliver, they do not poison)" \
                            || bad "$chaos_dlq messages dead-lettered after crashes"
if [ "$BASE_SET" != "EMPTY" ] && [ "$BASE_SET" = "$CHAOS_SET" ]; then
  ok "no work lost: identical SET of $chaos_decided installs decided after $KILLS matcher crashes"
else
  bad "decided-install set differs (baseline $base_decided vs chaos $chaos_decided) -> a crash dropped work"
fi
echo "  note: verdict VALUES wobble run-to-run even with no crashes (concurrent consumption); that is"
echo "        inherent nondeterminism, not a crash effect. this test asserts no LOSS, not bit-identity."

say "DONE  $([ "$FAILED" = 0 ] && printf '\033[32mCRASH-SAFE\033[0m' || printf '\033[31mSee FAILs\033[0m')"
exit "$FAILED"
