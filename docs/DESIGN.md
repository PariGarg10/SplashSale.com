# Holdfast: design

Problem P1: omnichannel inventory reservation and allocation.

## 1. The hard core (named before any code)

1. **No oversell across two replicas, with no global lock.** Every write locks only the
   (sku, node, bucket) rows it touches, and a `CHECK` constraint in Postgres refuses any
   row where `reserved + sold > on_hand - safety`.
2. **"Payment unknown" is a third outcome, not an error.** Stock stays held until the
   provider gives a real answer. We void the key before giving up, so a slow charge can
   never land after we released the stock.
3. **Allocation is set cover.** We search node sets of size 1, 2, 3 … and stop at the
   first size that covers the order. The search is bounded (24 candidates, 20,000 sets).
4. **Saga recovery.** The order row *is* the saga log. A lease says who drives it. When a
   replica dies, its lease runs out and the other replica's recovery loop continues from
   the saved status.

## 2. Components

```
                 ┌──────────── nginx (lb :8080) ────────────┐
   clients ────▶ │   round robin, retries only on connect   │
                 └───────┬───────────────────────┬──────────┘
                         ▼                       ▼
                ┌─────────────────┐     ┌─────────────────┐
                │ app1 (FastAPI)  │     │ app2 (FastAPI)  │   identical replicas
                │  API · saga ·   │     │  API · saga ·   │   each runs: reaper,
                │  workers        │     │  workers        │   recovery, heartbeat
                └───────┬─────┬───┘     └───┬─────┬───────┘
                        │     └──── HTTP ───┼─────┴──────▶ mock payments (:9000)
                        ▼                   ▼
                ┌─────────────────────────────────────────┐
                │ Postgres 16: the only shared state      │
                │ stock · reservations · orders (saga) ·  │
                │ shipments · order_events · idem. keys   │
                └─────────────────────────────────────────┘
   harness/ (separate): generator · load · chaos · replay · checker · benchmarks
```

Modules in `app/`, each with one job:

| module | job |
|---|---|
| `allocation.py` | pure planning: best plan, greedy baseline, explanation (no I/O) |
| `inventory.py` | row-level stock writes: hold / release / sell |
| `reservations.py` | hold life cycle: HELD → CHECKOUT → COMMITTED / RELEASED / EXPIRED |
| `orders.py` | order rows, leases, compare-and-set status changes |
| `saga.py` | the checkout state machine; the same code runs for requests and recovery |
| `idempotency.py` | Idempotency-Key claim / wait / take over / replay |
| `checkout.py` | the two write use-cases (reserve, checkout) |
| `workers.py` | background loops: expiry reaper, saga recovery, heartbeat |
| `main.py` | thin HTTP layer |

## 3. Data model

* `stock(sku, node_id, bucket, on_hand, safety, reserved, sold, available*)`.
  `available` is a generated column. CHECK `no_oversell`. Hot SKUs have 8 bucket rows.
* `reservations(id, idempotency_key, status, lines, plan, expires_at)` and
  `reservation_items(reservation_id, sku, node_id, bucket, qty)`: *which* units are held.
* `orders(id, idempotency_key, reservation_id, status, amount_minor, payment_key,
  lease_owner, lease_until, next_run_at, attempts)`: the saga.
* `shipments(order_id, node_id, sku, qty)`, `order_events` (audit of every transition).
* `idempotency_keys(scope, key, request_hash, state, owner, lease_until, response)`.

Money is integer minor units (`BIGINT`), never float.

## 4. Consistency model

* **Strong consistency on stock, through one Postgres primary.** We chose this over
  eventually consistent counters because an oversell is an automatic failure and stock
  is small. READ COMMITTED plus row locks is enough: every stock change is a single guarded
  `UPDATE … WHERE available >= qty` (or a `FOR NO KEY UPDATE` read and write in one
  transaction). Rows are always touched in `(sku, node, bucket)` order, so two buyers
  cannot deadlock.
* **Plan optimistically, hold pessimistically.** The plan uses an unlocked snapshot. If a
  node ran out in the meantime, `hold()` raises `Shortage`, the transaction rolls back,
  and we re-plan (at most 4 times, then 409).
* **Stock is held at reservation time, at specific nodes.** Allocation after payment then
  only turns `reserved` into `sold`; it cannot fail for lack of stock. This removes the
  worst saga branch ("charged, but nothing to ship").
* **Exactly-once effects on top of retries.** HTTP layer: idempotency keys. Payment: one
  provider key per order (`order-<id>`). Database steps: compare-and-set on
  `(status, lease_owner)`.
* **One clock.** Expiry and leases use Postgres `now()`, so clock drift between replicas
  doesn't matter.

### Checkout saga

```
PENDING ─charged─▶ PAID ─allocate─▶ CONFIRMED                 (201)
   ├─declined──▶ PAYMENT_DECLINED (release)                   (402)
   └─timeout───▶ PAYMENT_UNKNOWN ─lookup─▶ charged  → PAID
                     (stock held)         declined → PAYMENT_DECLINED
                                          not found → void → PAYMENT_FAILED (release)
PAID ─allocation error─▶ REFUND_PENDING ─refund─▶ REFUNDED (release)
```

What is saved: the order status, plus the reservation and its items. Who resumes: the
recovery loop on **every** replica. It claims orders whose lease ran out
(`FOR UPDATE SKIP LOCKED`), takes the lease, and runs the step for the saved status.
Re-running `PENDING` re-sends the charge with the same key, which is safe.

## 5. Failure modes

| failure | what happens | covered by |
|---|---|---|
| two buyers, last unit, two replicas | row lock serialises them; second gets `Shortage` → 409 | `test_last_unit…`, scenario |
| stock moved between plan and hold | rollback, re-plan up to 4× | `test_many_buyers…` |
| cart abandoned | reaper (every replica, 1 s) expires the hold, units return | `test_hold_then_expire…` |
| expiry races checkout | row lock on the reservation: exactly one wins | `test_expiry_racing…` |
| card declined | release stock in the same tx as `PAYMENT_DECLINED` | `test_declined…` |
| payment timeout | `PAYMENT_UNKNOWN`, stock held, reconcile with backoff | 3 tests + scenario |
| provider unreachable | stay unknown, never release on a guess | `test_unknown_stays…` |
| allocation fails after charge | refund, then release | `test_allocation_failure…` |
| kill -9 at any saga step | lease expires (15 s), other replica resumes | `test_recovery.py` (8 cases), `crash_demo.sh` |
| kill -9 mid-request | client retries same key; claim lease expires; takeover finds the order | `test_retry_takes_over…`, chaos run |
| same key, different body | 422 | test |
| hot SKU contention | 8 bucket rows; buyers skip busy rows, wait on only one | `hot_sku_bench.py` (4–5×) |
| any code bug that would oversell | `no_oversell` CHECK aborts the transaction | `test_check_constraint…` |

## 6. Allocation: approach and cost

Priority: fewest shipments, then shortest total distance, then node ids (deterministic).
Candidates are the 24 most useful nodes (most units of this order, then nearest), plus
greedy's own nodes. We try sizes k = 1…4 and stop at the first k that covers the order.
Worst case is C(24,4) = 10,626 sets, capped at 20,000 checks. Measured: p95 < 0.5 ms
per order. The result is compared with greedy, so it is never worse. Benchmark on 1,500
orders: split-shipment rate 96% → 59% (realistic carts) and 99% → 0% (trap carts).

## 7. Deliberately left out

* Re-optimising the allocation at payment time. The plan is fixed when stock is held:
  simpler and it cannot fail. Risk: a slightly worse plan if better stock appears later.
* Partial fulfilment / backorders: an order is all or nothing.
* Real payment provider and auth; the mock is in memory.
* Postgres high availability (one primary is a single point of failure; a managed HA
  Postgres would be next).
* Transactional outbox / events to other systems.
* Multi-currency, taxes, real geography (distance is straight-line km on a grid).
