#!/usr/bin/env bash
# Worked example "crash mid-saga": app1 is killed (SIGKILL, like kill -9) right after the
# payment succeeds and before allocation. The client retries with the same key through the
# load balancer; app2 finds the persisted saga, finishes allocation, and answers 201.
set -euo pipefail
cd "$(dirname "$0")/.."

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
curl -s -w "\nHTTP %{http_code}\n" -H "Idempotency-Key: $KEY" \
  -H 'Content-Type: application/json' -d "$BODY" localhost:8080/checkout

ORDER=$(curl -s -H "Idempotency-Key: $KEY" -H 'Content-Type: application/json' -d "$BODY" \
  localhost:8080/checkout | python3 -c 'import json,sys; print(json.load(sys.stdin)["order_id"])')
echo "== saga history of $ORDER"
python3 - "$ORDER" <<'PY'
import json, sys, urllib.request
order = json.load(urllib.request.urlopen(f"http://localhost:8080/orders/{sys.argv[1]}"))
for e in order["history"]:
    print(f"  {e['from_status'] or '-':>16} -> {e['to_status']:<10} by {e['replica']:<14} {e['note']}")
PY

echo "== bring app1 back without the crash switch"
docker compose up -d --no-deps app1
