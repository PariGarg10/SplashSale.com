#!/usr/bin/env bash
# One command, all the evidence: runs every proof and writes harness/out/report.html.
#   1. automated tests (real Postgres, in Docker)
#   2. the worked examples, live
#   3. the Definition-of-Done chaos run (5,000 checkouts, kill -9, replay, invariants)
#   4. both benchmarks
# Each step keeps going if an earlier one failed, so the report shows every result.
set -uo pipefail
cd "$(dirname "$0")/.."
TOOL="docker compose run --rm -T harness"

rm -f harness/out/*.json harness/out/junit.xml
echo "== 1/4 tests";      docker compose --profile tools run --rm -T tests; docker compose --profile tools rm -sf testdb >/dev/null
echo "== 2/4 scenarios";  harness/demo_mode.sh; $TOOL python scenarios.py
echo "== 3/4 chaos run";  harness/chaos.sh "${1:-5000}" app1
echo "== 4/4 benchmarks"; $TOOL python alloc_bench.py --orders 1000; $TOOL python hot_sku_bench.py --seconds 6
$TOOL python report.py
echo "open harness/out/report.html"
