#!/usr/bin/env bash
# Worked example "crash mid-saga": app1 is killed (SIGKILL, like kill -9) right after the
# payment succeeds and before allocation. The client retries with the same key through the
# load balancer; app2 finds the persisted saga, finishes allocation, and answers 201.
set -euo pipefail
cd "$(dirname "$0")/.."
export ALLOW_PAYMENT_HINT=true      # the demo forces "charge"; see demo_mode.sh
harness/demo_mode.sh

KEY="crash-demo-$(date +%s)"
BODY='{"lines":[{"sku":"EX-A","qty":1}],"ship_to":{"x_km":0,"y_km":0},"payment_outcome":"charge"}'

echo "== restart app1 armed to die at before_allocate"
APP1_CRASH_AT=before_allocate docker compose up -d --no-deps app1
until curl -sf localhost:8001/ready >/dev/null; do sleep 1; done

echo "== send the checkout straight to app1 (it will die mid-saga)"
curl -s -o /dev/null -w "app1 answered HTTP %{http_code} (000 = connection dropped)\n" \
  -H "Idempotency-Key: $KEY" -H 'Content-Type: application/json' -d "$BODY" \
  localhost:8001/checkout || true
sleep 1
docker compose ps app1 --format '{{.Name}}: {{.State}} {{.Status}}'

echo "== client retries with the same key through the load balancer"
# Right after a kill, nginx may still pick the dead replica once and answer 502.
# A real client retries a 502 with the same key; that is exactly what keys make safe.
for attempt in 1 2 3 4 5; do
  CODE=$(curl -s -o /tmp/crash_demo_body -w "%{http_code}" -H "Idempotency-Key: $KEY" \
    -H 'Content-Type: application/json' -d "$BODY" localhost:8080/checkout)
  echo "attempt $attempt: HTTP $CODE"
  [ "$CODE" != 502 ] && break
  sleep 1
done
cat /tmp/crash_demo_body; echo

# Pull the order id out of the JSON answer (plain sed, so the laptop needs no Python).
ORDER=$(sed -n 's/.*"order_id":"\([^"]*\)".*/\1/p' /tmp/crash_demo_body)
echo "== saga history of $ORDER"
# Printed from inside the harness container, which has Python.
docker compose run --rm -T harness python - "$ORDER" <<'PY'
import sys
from common import client
order = client().get(f"/orders/{sys.argv[1]}").json()
for e in order["history"]:
    print(f"  {e['from_status'] or '-':>16} -> {e['to_status']:<10} by {e['replica']:<14} {e['note']}")
PY

echo "== bring app1 back without the crash switch"
docker compose up -d --no-deps app1
