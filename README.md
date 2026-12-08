# SplashSale.com

SplashSale.com is the reservation, checkout and allocation engine for problem **P1, omnichannel
inventory reservation and allocation**. It holds a cart's units for 5 minutes, charges
the card, and picks the fulfilment nodes that need the fewest shipments. It does this
across two replicas without overselling, even when one replica is killed with `kill -9`
in the middle of a checkout.

![Dashboard](docs/dashboard.png)

* Design document: [`docs/DESIGN.md`](docs/DESIGN.md)
* Every decision explained in plain words: [`docs/DEFENCE.md`](docs/DEFENCE.md)
* Alternatives I considered and rejected: [`docs/DECISIONS.md`](docs/DECISIONS.md)

## Run it

You need Docker with Compose v2.

```bash
docker compose up -d --build
```

This starts Postgres, the mock payment provider, two API replicas (`app1`, `app2`) and an
nginx load balancer. A one-off seed job loads the demo data first.

| URL | what |
|---|---|
| http://localhost:8080 | dashboard (through the load balancer) |
| http://localhost:8080/docs | interactive API docs |
| http://localhost:8001 / :8002 | app1 / app2 directly |
| http://localhost:9000/charges | the mock provider's ledger |
| http://localhost:8080/metrics | Prometheus metrics |

**Ports:** the stack uses 8080, 8001, 8002 and 9000, and Postgres on **5433** (not 5432,
so a Postgres already installed on your laptop doesn't clash). If 5433 is taken too, pick
another: `DB_PORT=5434 docker compose up -d`.

**Demo mode (payment control).** For demos, a checkout may send `"payment_outcome":
"charge" | "decline" | "timeout"` to force what the mock provider does. That is **off by
default** and must stay off in production: otherwise anyone could choose their own payment
result. `make scenarios`, `make crash-demo` and `make report` turn it on for you
(`harness/demo_mode.sh`). To use the dashboard's payment dropdown, start with
`ALLOW_PAYMENT_HINT=true docker compose up -d`. A plain `docker compose up -d` turns it
off again.

**Tip:** `RESERVATION_TTL_S=60 docker compose up -d` shortens holds to 1 minute, so the
chaos run doesn't have to wait 5 minutes for abandoned carts to expire.

## Prove it works

One command runs every proof below and writes a single HTML report with a pass/fail
line for each Definition-of-Done item:

```bash
make report       # tests + scenarios + chaos run + benchmarks -> harness/out/report.html
```

Or one at a time:

```bash
make test         # 78 automated tests against a real Postgres (in Docker)
make scenarios    # the 7 worked examples from the problem, live, PASS/FAIL each
make crash-demo   # kill app1 right after payment; app2 finishes the order
make chaos        # Definition of Done: 5,000 checkouts + kill -9 + replay + invariants
make bench-alloc  # our allocation vs greedy on 1,500 orders
make bench-hot    # hot-SKU throughput: 1 bucket vs 8 buckets
make lint         # ruff, same as CI
```

CI (`.github/workflows/ci.yml`) runs lint, the full test suite against Postgres, an
"allocation must beat greedy" gate, and a `docker compose up` smoke test on every push.

The chaos checker also compares **what clients were told** with what the database holds:
no `201` without a confirmed order, no `402` that charged a card, no `409` that created an
order, and every `202` resolved in the end.

Without `make`, each target is a plain command, for example
`docker compose run --rm harness python scenarios.py` or `harness/chaos.sh 5000 app1`.

### Test it on new data

The default data is random but fixed (seed 2027). You can run the same crash test on
data the code has never seen:

```bash
DATA_SEED=999 LOAD_SEED=42 bash harness/chaos.sh     # different random stock, stores, prices and carts
DATA_DIR=data/sample bash harness/chaos.sh           # your own CSVs (path inside harness/)
make chaos DATA_DIR=data/sample                      # same, with make
make export-data                                     # default data as CSVs in harness/data/mine, to edit
docker compose run --rm harness python alloc_bench.py --from data/sample   # allocation vs greedy on it
```

Your data is three CSV files: `nodes.csv` (`id,kind,x_km,y_km`), `skus.csv`
(`id,name,price_minor`) and `stock.csv` (`sku,node_id,on_hand,safety,buckets`; more than
1 bucket marks a hot SKU). The loader stops with the file and line number if something is
wrong (unknown node, negative stock, duplicate id...). The format and a ready-made
example, `harness/data/sample/` (3 distribution centres, 24 stores, 18 electronics SKUs),
are in [`harness/data/README.md`](harness/data/README.md). The load test reads SKUs and
the map from the database, so it adapts to whatever you load. On the sample: 13/13
invariants PASS, 277 of ~284 units sold, reserved 0; allocation splits 94.7% → 58.3%.

### Results on my machine (from `make report`)

The full report is committed: [`harness/out/report.html`](harness/out/report.html)
(download and open it in a browser; `make report` regenerates it).

| check | result |
|---|---|
| automated tests | 77 passed, 1 skipped (a declined order never reaches allocation) |
| worked examples | 7/7 PASS; crash demo: `PAID` by app1 → `CONFIRMED` by app2 |
| 5,000 checkouts, app1 killed at 8 s | 0 gave up; 5 requests retried with the same key (502/503 while app1 was down); app1 served 1,327, app2 3,673 |
| replay 500 keys | 500/500 identical, orders 812 → 812 |
| invariants after holds expire | 13/13 PASS (incl. 5 client-view checks), reserved = 0, revenue 8,387,362 = captured 8,387,362 |
| allocation split rate (greedy → ours) | 96.1% → 58.8% realistic; 99.2% → 0.0% trap carts |
| allocation km per order (greedy → ours) | 597 → 579 realistic (3% less); 316 → 478 trap carts (**51% more**: one far parcel beats two near ones, see below) |
| hot SKU, 64 buyers, 8 buckets | 3.1–4.3× throughput across runs (3.12× in this run; cloud-like 3 ms commit), 2.5× raw |

## API

Every write needs an `Idempotency-Key` header.

| method | path | what |
|---|---|---|
| POST | `/reservations` | hold a cart for 5 minutes: `{"lines":[{"sku","qty"}],"ship_to":{"x_km","y_km"}}` |
| POST | `/checkout` | `{"reservation_id"}` **or** `{"lines", "ship_to"}` (one-step) |
| GET | `/orders/{id}` | order, shipments and saga history |
| GET | `/orders/{id}/explain` | why these nodes (chosen, rejected with reasons, greedy comparison) |
| POST | `/allocation/preview` | read-only: what would be picked right now |
| GET | `/reservations/{id}` | a hold and its plan |
| GET | `/api/invariants` | live self-check |

Checkout answers: `201 CONFIRMED`, `402 PAYMENT_DECLINED / PAYMENT_FAILED`,
`202 PAYMENT_UNKNOWN` (still resolving; poll the order), `409 OUT_OF_STOCK`,
`409 ALLOCATION_FAILED` (rare: paid, but the stock could not be allocated, so the payment
was refunded; the body is the order with `status: "REFUNDED"` plus `error` and `message`),
`410 RESERVATION_EXPIRED`, `422 IDEMPOTENCY_KEY_REUSED`, and `503 BUSY` with
`Retry-After: 1`: we lost the race for stock on every try but stock still exists. A
`BUSY` is not saved against the key, so retry with the **same** key and it runs again.

**Errors** always have the same shape: `{"error": "CODE", "message": "what went wrong"}`,
sometimes with extra fields (`sku` for `OUT_OF_STOCK`). A body that fails validation gets
`422 {"error": "INVALID_REQUEST", "message": "lines: Field required", "fields": [...]}`,
not FastAPI's default `{"detail": [...]}`.

**Replaying a 202.** A replay always returns the *original* answer. So if the first call
got `202 PAYMENT_UNKNOWN`, replaying the same key returns that same 202 (same `order_id`),
even after the order has settled. To learn the outcome, poll `GET /orders/{id}` until
`status` is final (`CONFIRMED`, `PAYMENT_DECLINED`, `PAYMENT_FAILED` or `REFUNDED`).
Replays never trigger a second charge.

**Keys are kept 24 hours** (`IDEMPOTENCY_RETENTION_H`). A cleanup loop on each replica
deletes finished keys older than that, 1,000 at a time; keys still `IN_PROGRESS` are never
deleted. The same key sent after 24 h counts as a new request. It still cannot create a
second order, because the key is also UNIQUE on orders and holds: the handler finds the
one it made before and answers with its current state. After 24 h a different body with
an old key is no longer refused with 422.

## Layout

```
app/        the service (see DESIGN.md §2 for what each module does)
mockpay/    mock payment provider: 15% decline, 5% timeout (half of those still charge)
harness/    data generator (random or your CSVs in harness/data/), load, chaos, replay,
            invariant checker, benchmarks, scenarios
tests/      pytest: allocation (incl. property test vs brute force), races, saga, recovery, chaos
docs/       DESIGN.md, DEFENCE.md, DECISIONS.md
```

## Known limits

* One Postgres primary is a single point of failure, and the throughput ceiling of the
  whole system.
* A hold's nodes are fixed when it is created. If better stock appears before payment,
  we don't re-plan.
* No partial fulfilment: an order ships whole or not at all.
* The mock provider keeps state in memory: restart it and the money check loses its ledger.
* **Settling an unknown payment relies on the provider's void.** When a charge timed out
  and the provider has no record of it, we *void* the key, so a slow charge can't land
  after we give the stock back. Our mock supports that, but a real provider may not be
  able to block a key that it hasn't seen yet. The fallback is **authorise, then capture**:
  authorise first (the authorisation expires on its own if never captured), and capture
  only after stock is allocated. An unknown authorisation then just lapses and never
  becomes a charge.
* A `PAYMENT_UNKNOWN` order keeps its stock until the provider answers. If the provider
  is down for hours, those units stay held (on purpose: we never release on a guess).
  After 10 checks or 10 minutes the order is flagged for manual review (dashboard tile,
  `splashsale_stuck_unknown_orders` gauge, an audit event) and keeps retrying.
* **Parcels beat kilometres.** The allocator ranks fewest parcels first, so one extra
  parcel always costs more than any distance saved. On trap carts that means ~50% more km
  to send 1 parcel instead of 2. Why: each parcel has a fixed pick/pack/label and carrier
  cost, and the customer gets one box. A cap like "no more than X% extra km" is easy to
  add, but X is a business decision.
* **Idempotency keys are kept 24 h.** After that the stored answer is gone, a retry runs
  again (it still finds the same order, so no duplicate), and a different body with an
  old key is no longer refused.
* **Busy retries.** In a stampede a request can lose every race for stock while stock
  still exists. It answers `503 BUSY` with `Retry-After: 1` (not saved against the key),
  so clients must retry with the same key. A client that gives up on 503 misses the sale.
* Distance is straight-line km on a map, not road distance.
* API replicas run one uvicorn worker each, so throughput is bound by Python. Scale by
  adding replicas.

## How this was built

All the work happened on one day (8 December 2026), in the order the commits show. No commit
is backdated or squashed. After a review of the first version, each fix went in as its
own commit with its tests (error shape, key cleanup, busy retries, refund answer, demo
mode off by default, claim renewal).

## With another week

1. Postgres HA (Patroni or a managed service) and a connection pooler (PgBouncer).
2. A transactional outbox so `CONFIRMED` orders publish an event exactly once.
3. Re-plan at payment time when a cheaper plan has appeared, and allow partial fulfilment.
4. Adaptive buckets: split a SKU automatically when its lock wait time climbs.
5. Real road distances and shipping cost instead of km, with per-node capacity limits.
6. Load-test in the cloud, and a Grafana board on the existing `/metrics`.
