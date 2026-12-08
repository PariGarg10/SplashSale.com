#!/usr/bin/env bash
# The Definition-of-Done run, end to end:
#   1. reset the demo data
#   2. fire 5,000 checkouts through the load balancer
#   3. kill -9 one replica in the middle of the run, then bring it back
#   4. replay 500 idempotency keys
#   5. wait for every hold to expire / every saga to finish, then check all invariants
#
# Usage: harness/chaos.sh [checkouts] [victim]      (defaults: 5000 app1)
# New data (optional, as environment variables):
#   DATA_DIR=data/sample   load your own CSVs (path inside harness/), see harness/data/README.md
#   DATA_SEED=999          or: different random stock, stores and prices (default 2027)
#   LOAD_SEED=42           different random carts and addresses (default 7)
# Tip:   start the stack with RESERVATION_TTL_S=60 to make step 5 take ~1 minute, not ~6.
set -euo pipefail
cd "$(dirname "$0")/.."

CHECKOUTS=${1:-5000}
VICTIM=${2:-app1}
TOOL="docker compose run --rm -T harness"

if [ -n "${DATA_DIR:-}" ]; then
  DATA_ARGS=(--from "$DATA_DIR"); DATA_LABEL="$DATA_DIR"
else
  DATA_ARGS=(--seed "${DATA_SEED:-2027}"); DATA_LABEL="random, seed ${DATA_SEED:-2027}"
fi

echo "== reset data ($DATA_LABEL)"
$TOOL python generate.py --reset "${DATA_ARGS[@]}"

echo "== load: $CHECKOUTS checkouts (killing $VICTIM in 8 s)"
$TOOL python load.py --checkouts "$CHECKOUTS" --concurrency 150 --seed "${LOAD_SEED:-7}" &
LOAD_PID=$!

sleep 8
echo "== kill -9 $VICTIM"
KILLED_AT=$(date +%H:%M:%S)
docker compose kill -s SIGKILL "$VICTIM"
sleep 12
echo "== restart $VICTIM"
# plain "docker start": compose would also re-run the seed job and the other dependencies
docker start "$(docker compose ps -aq "$VICTIM")" >/dev/null
mkdir -p harness/out
printf '{"name":"chaos","ok":true,"victim":"%s","killed_at":"%s","down_seconds":12,"checkouts":%s,"data":"%s"}\n' \
  "$VICTIM" "$KILLED_AT" "$CHECKOUTS" "$DATA_LABEL" > harness/out/chaos.json

wait "$LOAD_PID"

echo "== replay 500 idempotency keys"
$TOOL python replay.py --sample 500

echo "== wait for holds to expire, then check invariants"
$TOOL python check.py --wait 420 --client-results out/results.jsonl
