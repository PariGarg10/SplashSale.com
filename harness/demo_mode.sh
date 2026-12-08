#!/usr/bin/env bash
# Turns ON the demo-only payment control on both replicas: a checkout may then send
# "payment_outcome": "charge" | "decline" | "timeout" to force what the mock provider does.
# It is OFF by default because in production nobody may pick their own payment result.
# The worked examples, the crash demo and the report need it, so they call this first.
# Turn it off again with:  docker compose up -d
set -euo pipefail
cd "$(dirname "$0")/.."

if [ "$(docker compose exec -T app1 printenv ALLOW_PAYMENT_HINT 2>/dev/null)" = "true" ] &&
   [ "$(docker compose exec -T app2 printenv ALLOW_PAYMENT_HINT 2>/dev/null)" = "true" ]; then
  exit 0
fi
echo "== demo mode: restarting app1 and app2 with ALLOW_PAYMENT_HINT=true"
ALLOW_PAYMENT_HINT=true docker compose up -d --no-build --no-deps app1 app2
for port in 8001 8002; do
  until curl -sf "localhost:$port/ready" >/dev/null; do sleep 1; done
done
