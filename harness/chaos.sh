#!/usr/bin/env bash
# The Definition-of-Done run, end to end:
#   1. reset the demo data
#   2. fire 5,000 checkouts through the load balancer
#   3. kill -9 one replica in the middle of the run, then bring it back
#   4. replay 500 idempotency keys
#   5. wait for every hold to expire / every saga to finish, then check all invariants
#
# Usage: harness/chaos.sh [checkouts] [victim]      (defaults: 5000 app1)
# Tip:   start the stack with RESERVATION_TTL_S=60 to make step 5 take ~1 minute, not ~6.
set -euo pipefail
cd "$(dirname "$0")/.."

CHECKOUTS=${1:-5000}
VICTIM=${2:-app1}
TOOL="docker compose run --rm -T harness"

echo "== reset data"
$TOOL python generate.py --reset

echo "== load: $CHECKOUTS checkouts (killing $VICTIM in 8 s)"
$TOOL python load.py --checkouts "$CHECKOUTS" --concurrency 150 &
LOAD_PID=$!

sleep 8
echo "== kill -9 $VICTIM"
KILLED_AT=$(date +%H:%M:%S)
docker compose kill -s SIGKILL "$VICTIM"
sleep 12
echo "== restart $VICTIM"
docker compose start "$VICTIM"
mkdir -p harness/out
printf '{"name":"chaos","ok":true,"victim":"%s","killed_at":"%s","down_seconds":12,"checkouts":%s}\n' \
  "$VICTIM" "$KILLED_AT" "$CHECKOUTS" > harness/out/chaos.json

wait "$LOAD_PID"

echo "== replay 500 idempotency keys"
$TOOL python replay.py --sample 500

echo "== wait for holds to expire, then check invariants"
$TOOL python check.py --wait 420 --client-results out/results.jsonl
