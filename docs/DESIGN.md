# SplashSale.com: design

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

Each module in `app/` has one job; the docstring at the top of each file says which.

## 3. Data model

* `stock(sku, node_id, bucket, on_hand, safety, reserved, sold, available*)`: one row per
  bucket (hot SKUs have 8). `available` is generated; CHECK `no_oversell`.
* `reservations` + `reservation_items`: *which* units are held, where, until when.
* `orders`: the saga (status, payment key, lease, attempts). `order_events`: audit log.
* `idempotency_keys`: claim, request hash, stored response. Money is integer minor units.

## 4. Consistency model

* **Strong consistency on stock, through one Postgres primary**, because an oversell is
  an automatic failure. READ COMMITTED plus row locks: every stock change is one guarded
  `UPDATE … WHERE available >= qty`, rows touched in `(sku, node, bucket)` order so two
  buyers cannot deadlock. Expiry and leases use Postgres `now()`: one clock.
* **Plan optimistically, hold pessimistically.** The plan uses an unlocked snapshot. If a
  node ran out meanwhile, `hold()` raises `Shortage` and we re-plan (4 times, then 409).
* **Stock is held at specific nodes before payment**, so allocation only turns `reserved`
  into `sold` and cannot fail for lack of stock ("charged, nothing to ship" can't happen).
* **Exactly-once effects on top of retries**: idempotency keys (HTTP), one provider key
  per order (payment), compare-and-set on `(status, lease_owner)` (database).

### Checkout saga

```
PENDING ─charged─▶ PAID ─allocate─▶ CONFIRMED                 (201)
   ├─declined──▶ PAYMENT_DECLINED (release)                   (402)
   └─timeout───▶ PAYMENT_UNKNOWN ─lookup─▶ charged  → PAID
                     (stock held)         declined → PAYMENT_DECLINED
                                          not found → void → PAYMENT_FAILED (release)
PAID ─allocation error─▶ REFUND_PENDING ─refund─▶ REFUNDED (release)
```

Saved: the order status, the reservation and its items. Resumed by: the recovery loop on
**every** replica, which claims orders whose lease ran out (`SKIP LOCKED`) and runs the
step for the saved status; re-sending a charge reuses its key, so it is safe. An order still
`PAYMENT_UNKNOWN` after 10 checks or 10 minutes is flagged for manual review (event,
gauge, dashboard tile) and keeps retrying.

## 5. Failure modes (the six that matter most)

| failure | what happens | covered by |
|---|---|---|
| two buyers, last unit, two replicas | row lock serialises them; second gets `Shortage` → 409 | `test_last_unit…`, scenario |
| payment timeout | `PAYMENT_UNKNOWN`, stock held, lookup → void → settle, with backoff | 4 tests + scenario |
| kill -9 at any saga step | lease expires (15 s), the other replica resumes from the saved status | `test_recovery.py`, `crash_demo.sh` |
| kill -9 mid-request | client retries the same key; claim expires; takeover finds the order | `test_two_replicas_retry…`, chaos run |
| cart abandoned | reaper (every replica, 1 s) expires the hold, units return | `test_hold_then_expire…` |
| a bug that would oversell | `no_oversell` CHECK refuses it; `hold()` turns that into re-plan / 409 | `test_check_violation…` |

Declines, refunds, expiry racing checkout, key misuse and hot-SKU contention are tested
too (`tests/`, explained in `DEFENCE.md`). The options I rejected, and why, are in
[`DECISIONS.md`](DECISIONS.md).

## 6. Allocation: approach and cost

Fewest shipments, then shortest distance, then node ids (deterministic). We search node
sets of size 1…4 among the 24 most useful nodes plus greedy's own, stopping at the first
size that covers the order: at most C(24,4) = 10,626 sets, capped at 20,000; p95 < 0.5 ms.
Never worse than greedy; split rate 96% → 59% (realistic) and 99% → 0% (trap carts).
One extra parcel always outweighs distance: on trap carts we drive 51% further for one box.

## 7. Deliberately left out

Re-planning at payment time (the plan is fixed when stock is held: simpler, cannot fail),
partial fulfilment, a real payment provider, Postgres HA, an outbox for events, and
multi-currency / real road distances. Each is a "next week" item in the README.
