# Defence notes: every choice, and why

Read this before the panel interview. Each section says **what** I did, **why**, and
**what I'd say if pushed**. Plain words, no buzzwords.

---

## 1. The project in 30 seconds

A shop runs a flash sale. Thousands of people try to buy the same few items at once.
SplashSale.com:

1. **holds** a shopper's items for 5 minutes (a "reservation"),
2. **charges** their card,
3. **picks** which warehouse or store ships it, using as few parcels as possible,
4. never sells the same unit twice, even with 2 servers and one of them crashing.

If someone asks *"what's the hardest part?"*, answer: **not overselling when two servers
write at the same time, and finishing an order correctly when a server dies halfway.**

---

## 2. Technology choices

| choice | why | if pushed |
|---|---|---|
| **Python + FastAPI** | Short, readable code. FastAPI validates request bodies for me (pydantic) and gives free API docs at `/docs`. | "Python is slower than Go, but here the bottleneck is the database lock, not CPU. More replicas fix the CPU part." |
| **Postgres** | I need *transactions*, *row locks* and *CHECK constraints*. Those three solve oversell for me. | "Redis is faster but has no multi-row transactions or constraints, so I'd have to rebuild them by hand. Stock correctness matters more than speed." |
| **psycopg 3 + connection pool** | Plain SQL. I can see exactly which rows each query locks. | "An ORM hides the locking. For this problem the locking *is* the design, so I wanted it visible." |
| **No Kafka / RabbitMQ** | Postgres can do queue-like work with `FOR UPDATE SKIP LOCKED`. Fewer moving parts means fewer ways to fail live. | "I'd add a broker for an outbox or events later. Nothing here needs one." |
| **nginx load balancer** | Spreads requests over app1 and app2. If one is dead, nginx tries the other. | "nginx never re-sends a POST that already reached a server. The *client* retries with the same idempotency key, which is safe." |
| **Mock payment service** | The problem says to mock it: 15% decline, 5% timeout. | "Outcomes come from a hash of the key, so runs are repeatable." |
| **Docker Compose** | `docker compose up` starts everything, as the brief requires. | |
| **Plain HTML/CSS/JS dashboard** | No build step, nothing to install, served by the app itself. | "A React app would be more code for the same result." |

---

## 3. How stock is stored (the `stock` table)

One row per **(sku, node, bucket)**:

* `on_hand`: units at the node when the sale started
* `safety`: units kept for in-store shoppers. Online orders can't take them.
* `reserved`: units held by carts or by checkouts in progress
* `sold`: units given to confirmed orders
* `available`: **computed by Postgres** = `max(on_hand − safety, 0) − reserved − sold`

So `sold + reserved + available + safety = on_hand` is true **by definition**. The real
test (done by the checker) is that `reserved` matches the open holds and `sold` matches
the shipments, which are stored separately.

**The CHECK constraint `no_oversell`:** `reserved + sold <= max(on_hand − safety, 0)`.
Even if my Python code had a bug and tried to oversell, **Postgres refuses the write**
and the whole transaction rolls back. It's my last line of defence. There's a test that
tries it on purpose (`test_check_constraint_is_the_last_line_of_defence`).

**And the customer still gets a sensible answer.** `hold()` runs inside a savepoint and
catches that CHECK error, turning it into `Shortage` ("this node ran out"). The caller
then re-plans, and in the end answers **409 out of stock** or **503 busy** (below), never
a **500**. The savepoint matters: without it, one failed statement would poison the whole
transaction. Tests simulate the bug (an UPDATE missing its `available >= qty` guard) and
check for no 500, no order, no charge, and stock unchanged.

---

## 4. Zero oversell without a global lock (hard core #1)

**What a global lock would be:** "lock the whole inventory table, then check, then
write." Safe, but only one buyer at a time in the whole shop.

**What I do instead:** each buyer locks **only the rows they need**. Buying a shirt in
Delhi doesn't block buying shoes in Mumbai.

The key SQL (in `inventory.py`):

```sql
UPDATE stock SET reserved = reserved + :qty
WHERE sku = :sku AND node_id = :node AND bucket = :b AND available >= :qty
```

This is **check-and-write in one statement**. Postgres locks the row, re-checks
`available >= qty` against the *latest* data, and only then writes. Two buyers racing
for the last unit: the first gets the lock and takes it, the second waits, re-checks,
sees `available = 0`, and updates nothing → we answer **409 OUT_OF_STOCK**.

**Plan first, then hold.** Planning reads stock **without locks** (fast). Then `hold()`
tries to take the units. If someone took them in between, `hold()` raises `Shortage`,
the transaction is rolled back, and we plan again with fresh numbers (up to 6 times).
This is called *optimistic planning, pessimistic holding*.

**Busy is not sold out.** In a stampede, other buyers can take the exact rows we planned
on 6 times in a row while another store still has plenty. Answering 409 then would be
wrong, and worse, the 409 would be saved against the key, so the shopper could never get
past it. So after the last try we read stock again: if **no** plan covers the cart, it's
a real **409 OUT_OF_STOCK**. If one does, the answer is **503 BUSY** with `Retry-After: 1`,
and it is **not** saved against the key, so a retry with the same key runs again (the load
test, the dashboard and any sensible client retry 503 with the same key). Metric:
`splashsale_busy_total`. Test: 60 buyers on 2 replicas fight over a warehouse's 20 units
while a store has 500: all 60 get their unit, none sees a 409.

**No deadlocks:** a deadlock is when A waits for B and B waits for A. I prevent it by
always touching rows **in the same order**: sorted by `(sku, node, bucket)`. If everyone
queues in the same order, nobody can wait in a circle.

**Isolation level:** Postgres's default, READ COMMITTED. I don't need SERIALIZABLE,
because every decision that matters is made inside a single guarded `UPDATE` that
re-checks the latest row.

---

## 5. Hot SKUs: buckets (Level 3)

**Problem:** in a flash sale everyone wants SKU-01. Even with row locks, all those buyers
queue on **one row**, and each waits for the previous one to commit.

**Fix:** split a hot SKU's stock at a node into **8 bucket rows**. For example, 96 units
become 8 rows of 12. A buyer:

1. tries a random bucket with enough stock **that nobody is writing right now**
   (`FOR NO KEY UPDATE SKIP LOCKED`: skip busy rows, don't wait),
2. if all are busy, **waits for just one** bucket (picked at random),
3. only if no single bucket has enough (a big order), locks all buckets in order and
   takes from several.

**Measured** (`harness/hot_sku_bench.py`, 64 buyers on one SKU):

| setting | 1 bucket | 8 buckets | gain |
|---|---|---|---|
| cloud-like disk (3 ms commit) | 242 holds/s | 1,031 holds/s | **4.3×** |
| local SSD | 656 | 1,612 | **2.5×** |

**Why the gain depends on disk speed:** a row lock is held until COMMIT finishes. Slow
commits mean a longer hold, so more queueing and more benefit from spreading out.

**Story worth telling (two real bugs the benchmark found):**

1. *First version:* if all buckets were busy, a buyer jumped straight to step 3 and locked
   **all** buckets. Then everyone else saw "all busy" too and did the same: a **lock
   convoy**. Gain was only 1.1×. Adding step 2 (wait on one bucket) fixed it.
2. *Second version:* a deadlock. In Postgres, when a `SELECT … FOR UPDATE` locks a row and
   that row then **fails** the `available >= qty` re-check, the lock is **kept anyway**.
   The query then moved on to the next row and waited, still holding the first one.
   That's a hidden circle. The fix has two parts. (a) The waiting step picks a bucket with
   a plain read and then updates *that one row* by primary key, so a single statement
   never holds one row while waiting on another. (b) Each attempt runs inside a
   **savepoint**; if it took nothing, rolling back the savepoint releases any stray lock.
   Postgres deadlock count went from 167 to **0**, and the hot test went from 38 s to
   0.5 s.

Panels like hearing that you measured, found your own bug, and fixed it.

**Why `FOR NO KEY UPDATE` and not `FOR UPDATE`?** `reservation_items` has a foreign key
to `stock`. Inserting a child row takes a light "key share" lock on the parent row.
`FOR UPDATE` conflicts with that lock; `FOR NO KEY UPDATE` doesn't. We never change the
key columns, so the lighter lock is correct and avoids pointless waiting.

---

## 6. Holds and expiry

* A hold is a `reservations` row plus `reservation_items` (exactly which units, at which
  node and bucket).
* Status flow: `HELD → CHECKOUT → COMMITTED`, or `→ RELEASED` / `→ EXPIRED`.
* **Expiry without any API call:** each replica runs a **reaper** thread every second:
  ```sql
  UPDATE reservations SET status='EXPIRED' WHERE id IN (
     SELECT id FROM reservations WHERE status='HELD' AND expires_at <= now()
     LIMIT 200 FOR UPDATE SKIP LOCKED) RETURNING id
  ```
  then gives those units back. `SKIP LOCKED` means two replicas never grab the same
  holds. There is a partial index on `expires_at WHERE status='HELD'`, so this query
  stays fast.
* **Expiry vs checkout race:** checkout does `UPDATE … SET status='CHECKOUT' WHERE
  status='HELD' AND expires_at > now()`. Both sides lock the same reservation row, so
  exactly one wins. Test: `test_expiry_racing_checkout_never_double_counts`.
* **Every status change is guarded** (`WHERE status = 'expected'`). Releasing twice is
  impossible: the second attempt changes 0 rows and we skip giving the stock back.
* **Why the database clock (`now()`)?** If app1's clock were 2 minutes fast, it would
  expire holds early. Using one clock (Postgres) removes that whole class of bugs.

---

## 7. Allocation: fewest shipments (hard core #3)

**Rule:** fewest parcels first, then shortest total distance, then node id (so the
answer is the same every time).

**Why greedy fails:** greedy says "for each item, use the nearest node that has it." In
the worked example, W1 (10 km) has A and B, S7 (5 km) has C, and W2 (40 km) has all
three. Greedy picks W1 + S7 = **2 parcels**. The best answer is W2 = **1 parcel**.

**My approach (`allocation.py`):** a small set-cover search.

1. Keep the **24 most useful** nodes (most units of this order, then nearest), plus the
   nodes greedy would use.
2. Try every set of **1 node**. Does any cover the whole order? Pick the shortest.
3. If not, try every set of **2**, then **3**, then **4**. Stop at the first size that works.
4. Compare with greedy and keep the better plan, so it's **never worse than greedy**.

**Cost / bound:** worst case C(24,4) = 10,626 sets, plus a hard cap of **20,000 checks**.
If the cap is hit, we keep the best plan found so far (flagged as `budget_hit`).
Measured: **p95 under 0.5 ms** per order.

**Results** (`harness/alloc_bench.py`):

| test set | greedy split rate | ours |
|---|---|---|
| 1,000 realistic carts | 96.1% | **58.8%** |
| 500 "trap" carts | 99.2% | **0.0%** |

| test set | km per order, greedy | ours |
|---|---|---|
| 1,000 realistic carts | 597 | 579 (3% less) |
| 500 "trap" carts | 316 | **478 (51% more)** |

**The trade-off, said plainly: parcels beat kilometres.** The rule compares parcels
first, so **one extra parcel always costs more than any distance it would save**. On
realistic carts that also happens to save a little distance. On trap carts (built so that
two close stores cover the cart, but only a far warehouse covers it alone) we travel
about half again as far to send one parcel instead of two. On my sample CSV data it is
the same story: 10% less km on realistic carts, 33% more on traps.

Why parcels first:
* **Money:** each parcel pays its own pick, pack and label cost, and the carrier's minimum
  charge. In a flash sale with cheap items, that fixed cost per parcel is bigger than the
  extra kilometres.
* **The customer:** one box, one tracking number, one delivery.
* **The brief** ranks fewest shipments first.

A guardrail I considered and left out: refuse a 1-parcel plan if it is more than X km
(say 50%) longer than the best 2-parcel plan. It's a one-line change in `cost()`, but X is
a business number (carrier rates, delivery promise), not an engineering one, so I'd ask
the business before picking it.

**Correctness proof in tests:** a property test (Hypothesis) generates 300 random small
networks and compares my answer against **brute force over every possible node set**.
They must match exactly.

**When do we allocate?** When stock is *held*, not after payment. So the "allocate" step
after payment only turns `reserved` into `sold` at nodes we already hold, and it
**cannot run out of stock**. That removes the worst case: "we charged the card but have
nothing to ship."

**Explanation API (Level 3):** `GET /orders/{id}/explain` returns the chosen nodes, the
rejected nodes with a reason in plain English ("safety stock: 2 of its 3 are kept for in-store shoppers…",
"missing EX-C: using it would add a second shipment", "could ship everything, but is
30 km farther"), and the greedy plan for comparison. It's saved with the hold, so it
explains the decision **as it was made**, even if stock changes later.

**Safety stock:** the planner only sees `available`, which already excludes safety, so
it can't plan on safety stock. The CHECK constraint guarantees it even if the planner
were wrong.

---

## 8. Checkout saga (hard core #2 and #4)

A **saga** is a multi-step process where each step can fail, and failure means undoing
what was done before.

```
PENDING ──charged──▶ PAID ──allocate──▶ CONFIRMED          → 201
   ├──declined──▶ PAYMENT_DECLINED (give stock back)       → 402
   └──timeout───▶ PAYMENT_UNKNOWN (keep stock!)            → 202
PAID ──allocation broke──▶ REFUND_PENDING ──▶ REFUNDED     (refund, then give stock back)
```

### "Undo exactly what was done"

| failed at | what was done before | undo |
|---|---|---|
| reserve | nothing committed | transaction rollback |
| payment declined | stock held | release stock |
| payment unknown | stock held, card maybe charged | wait for the truth (below) |
| allocation | stock held, card charged | refund the card, then release stock |

### Payment "unknown" (the trickiest bit)

A timeout means the provider **may or may not** have charged the card. So we:

1. mark the order `PAYMENT_UNKNOWN` and answer the client **202** ("still working"),
2. **keep the stock held** (releasing it could sell it to someone else, and then this
   customer, who *was* charged, gets nothing),
3. a background loop **asks the provider** (`GET /charges/{key}`):
   * charged → continue to allocation → CONFIRMED
   * declined → release → PAYMENT_DECLINED
   * not found → **void the key first** (`POST /charges/{key}/void`), then release →
     PAYMENT_FAILED
   * provider unreachable → try again later (backoff 1, 2, 4 … 30 s), **never guess**

**Why void before giving up?** "Not found" might only mean "still in flight". Voiding
tells the provider to refuse that key from now on, so a late charge can't land after
we've given the stock away. The mock implements this; a real provider's "cancel payment
intent" does the same job.

**If asked "what if a real provider can't void a key it hasn't seen?":** then I'd switch
to **authorise, then capture**. Authorise the card first (this only reserves the money,
and the authorisation expires by itself if nobody captures it), and capture only after the
stock is allocated. An unknown authorisation just lapses, so no money moves by mistake.
This is listed under Known limits in the README.

**Stuck orders get a human.** If an order is still `PAYMENT_UNKNOWN` after **10 checks or
10 minutes**, we write one "needs manual review" event, the `splashsale_stuck_unknown_orders`
gauge goes up (so an alert can fire), and the dashboard tile turns amber. The order
**keeps retrying**: flagging tells a person to look, it does not decide anything about
the money.

### Idempotent payment calls

Every order has one provider key: `order-<uuid>`. Sending the same charge twice returns
the first result. So re-running a step after a crash **never charges twice**.

### Crash recovery: what is saved, who resumes

* **What is saved:** the order row (its `status` says which step comes next), the
  reservation and its items, and an audit trail in `order_events`.
* **Leases:** while a server works on an order it writes `lease_owner = "app1/ab12cd"`
  and `lease_until = now() + 15 s`. Every status change is a **compare-and-set**:
  `UPDATE orders SET status = new WHERE id = ? AND status = old AND lease_owner = me`.
  If someone else took over, my update changes 0 rows and I stop (`LostLease`).
* **Who resumes:** every replica runs a **recovery loop** every 2 s. It picks orders that
  are still in progress whose lease has run out (`FOR UPDATE SKIP LOCKED`), takes the
  lease, and runs the step for the saved status. **It's the same code the request
  uses**; there is no separate recovery code path that could have its own bugs.
* **Why does every replica run it?** If only app1 ran recovery and app1 died, nobody
  would recover anything.
* **Proof:** `test_recovery.py` kills the saga at every step (`before_charge`,
  `after_charge`, `before_allocate`) for every payment outcome and checks the other
  replica finishes it correctly with the card charged at most once. `crash_demo.sh` does
  the same live with a real SIGKILL. The saga history shows `PAID by app1` →
  `CONFIRMED by app2`.

**How crashes are injected:** `faults.py`. Setting `CRASH_AT=before_allocate` makes the
process `SIGKILL` itself at that line, exactly like `kill -9` from outside. Tests raise a
`SimulatedCrash` instead (a `BaseException`, so normal `except Exception` cleanup doesn't
run, just like a real kill).

**Docker detail:** `init: true` in compose. Without it, uvicorn is PID 1 inside the
container, and Linux **ignores SIGKILL sent to PID 1 from inside its own container**. I
hit this: the crash switch did nothing until I added `init: true`.

---

## 9. Idempotency keys

Every write needs an `Idempotency-Key` header.

| situation | what happens |
|---|---|
| first request with a key | insert the key as `IN_PROGRESS`, run, save the response as `DONE` |
| same key again, first one finished | return the **saved** response (same status code, same body) |
| same key again **while the first is still running** | wait (poll every 50 ms, up to 20 s), then return the first one's response. The running request **renews its claim every 5 s**, so a slow but alive request is never taken over |
| same key, first server **died** | it stops renewing, so its claim expires after 15 s; we take over. The handler finds the order the first attempt created (orders have a UNIQUE `idempotency_key`) instead of making a new one |
| same key, **different body** | 422 IDEMPOTENCY_KEY_REUSED (we store a SHA-256 of the body) |
| business errors (409 out of stock) | saved too, so a replay gets the same 409 |
| 503 BUSY (lost every stock race, stock still exists) | **not** saved: the retry runs again |
| key older than 24 h | deleted by the cleanup loop (DONE keys only, never IN_PROGRESS). A late retry still finds the same order through the UNIQUE key on orders |
| replay of a **202** (payment unknown) | the same 202 again, even after the order settled. The client polls `GET /orders/{id}` for the final status |

**Three transactions, not one.** Claim the key → do the work → store the response. They
can't be one transaction, because the card charge happens in the middle and can't be
rolled back. So a crash can land between any two of them.

**Why two layers (key table + unique keys on orders/reservations)?** The key table gives
"replay the same response". The unique column is what makes "never create a second
order" true even after a crash, because the database enforces it. Test: the first owner
dies at each of the 4 crash points, then **two replicas retry the same key at the same
moment**. Both get the same answer, with 1 order and 1 charge.

**Proof:** `test_retry_while_first_call_is_running…` (10 copies at once → 1 order) and
the chaos run: **500/500 replays identical, orders 813 → 813**.

---

## 10. Tests (aimed at risk, not happy paths)

79 tests (`tests/`), all against a **real Postgres**, because locks and constraints
don't exist in a fake.

| file | what it tries to break |
|---|---|
| `test_allocation.py` | worked examples, safety stock, splitting, determinism, budget, **property test vs brute force**, more than 24 candidate nodes (still valid, never worse than greedy) |
| `test_reservations.py` | last-unit race on 2 replicas, 200 buyers for 48 units, hot buckets, multi-bucket orders, CHECK constraint (never a 500), losing every race while stock exists is 503 BUSY not 409 (`test_busy.py`), expiry racing checkout |
| `test_checkout.py` | every payment outcome, unknown → charged / not charged / unreachable, refund path, expired & reused reservations, stuck unknown payments flagged after 10 checks / 10 minutes |
| `test_idempotency.py` | replay, concurrent duplicates, body mismatch, missing key, takeover after crash, **two replicas retrying a dead owner's key at every crash point**, replayed 202, a slow request keeps its claim, old keys cleaned up (never in-progress ones) |
| `test_recovery.py` | crash at 3 points × 3 payment outcomes; audit log shows who finished; the dashboard counts the rescued order |
| `test_chaos.py` | 5 seeds × 160 random buyers on 2 replicas with random crashes, then: stock balances, nothing left reserved, **money adds up exactly** |
| `test_api.py` | the HTTP layer: a bad body is `422 INVALID_REQUEST` with the field named (not FastAPI's `{"detail"}`), preview with no stock has a message, 404 has the same shape |
| `test_busy.py` | losing every stock race while stock exists is a retryable `503 BUSY`, a real sell-out is still 409, 60 buyers on a hot node with stock elsewhere all succeed |
| `test_test_data.py` | the CSV loader: the sample loads, export → load gives back the same data, and 10 kinds of broken file are each rejected with the right message |

The `FakeGateway` in tests behaves like a real provider (idempotent by key, can be
"unreachable").

---

## 11. The harness (`harness/`, separate from app code)

| script | job |
|---|---|
| `generate.py` | 5 warehouses, 200 stores, 50 SKUs, ~1,200 sellable units; same seed, same data. Or `--from DIR` loads your own CSVs; `--export DIR` writes the data out as CSVs |
| `load.py` | 5,000 checkouts at 150 concurrency; retries with the **same key** on dropped connections. Reads the SKUs and map from the database, so it works on any data |
| `chaos.sh` | reset, load, `kill -9 app1` at 8 s, restart, replay, wait, check. `DATA_DIR=` / `DATA_SEED=` / `LOAD_SEED=` switch the data |
| `replay.py` | resend 500 random keys; responses must be identical, order count must not grow |
| `check.py` | invariants **written separately from the app** (a checker that reuses the app's queries would share its bugs) + money vs the provider's ledger |
| `scenarios.py` | the 7 worked examples, live |
| `crash_demo.sh` | the crash worked example, live |
| `alloc_bench.py`, `hot_sku_bench.py` | the numbers in sections 5 and 7 |
| `report.sh` + `report.py` | runs all of the above and writes one HTML report (see below) |

### Testing on data I have never seen

A test that only passes on one dataset proves less than it looks. So the whole crash test
can run on **new data** with one command:

* **New random data:** `DATA_SEED=999 LOAD_SEED=42 bash harness/chaos.sh`. Different stock
  levels, store positions, prices and carts.
* **Your own data:** three CSV files (`nodes.csv`, `skus.csv`, `stock.csv`) in a folder
  under `harness/data/`, then `DATA_DIR=data/mine bash harness/chaos.sh`. Format in
  `harness/data/README.md`. `make export-data` writes the default data as CSVs to start
  from.

What had to change to make this work:
1. `generate.py --from DIR` reads the CSVs and **checks them first**: unknown node or
   SKU, negative or non-numeric stock, duplicate ids, a point off the map, an `EX-` id
   (kept for the worked examples). It stops with the file and line number, so a typo
   never turns into a confusing failure later.
2. `load.py` used to assume `SKU-01..SKU-50`. Now it asks the database which SKUs exist
   (hot = split into buckets, gets 8× demand) and where the nodes are (shoppers anywhere
   in that box).
3. `alloc_bench.py --from DIR` runs the allocation benchmark on it. It tells warehouses
   and stores apart by `kind`, not by name.
4. The proof report shows which data the chaos run used.

Tried on a ready-made sample that looks nothing like the default (`harness/data/sample/`:
3 distribution centres and 24 stores on a 600 × 400 km map, 18 electronics SKUs, 3 hot):
**13/13 PASS**, reserved 0, 277 of ~284 units sold, revenue = captured. Allocation split
rate 94.7% → 58.3% (realistic), 90.8% → 0% (traps). With seed 999: 13/13 PASS too.

If they ask "would it work on our data?": "Give me three CSVs and it runs the same
crash test on them in one command."

### Checking what clients were told (not only the database)

A database can look perfect while the API lied to a customer. So after the chaos run,
`check.py --client-results` reads every response the load generator got and checks it
against the database:

* a `201` (confirmed) must have a `CONFIRMED` order behind it, so no **phantom success**,
* a `402` (payment failed) must have a failed order, with no money kept,
* a `409` (out of stock) must not have created an order,
* a `202` (still checking payment) must have ended in a final state,
* no request is lost.

**If asked "why check the client side?":** the customer only sees the HTTP answer. If we say
"confirmed" and then cancel, that's a bug even when stock and money add up.

### One-command proof report

`make report` runs the tests, the 7 scenarios, the chaos run and both benchmarks. Each
script saves a small JSON result in `harness/out/`, and `report.py` turns them into
`harness/out/report.html`: a table of every Definition-of-Done line with PASS/FAIL and the
evidence next to it, the completion levels, tests per file, and the benchmark tables.

**Why:** reviewers don't have to trust my README numbers. One command shows them, on
their own machine.

### CI and lint

`.github/workflows/ci.yml` runs on every push:
1. `ruff check .` (unused imports, real bugs like unused loop variables, sorted imports),
2. all tests against a real Postgres service,
3. the allocation benchmark, which fails the build if we ever do worse than greedy,
4. `docker compose up`, a `/ready` check, and the live scenarios.

Lint rules are in `ruff.toml`. I picked a small set (bugs, basic style, simpler code)
and skipped auto-formatting, so the code keeps its hand-written layout.

---

## 12. Dashboard

`http://localhost:8080` is a small control room with five tabs. The top bar always shows
which replicas are up, a live "Invariants hold" badge, and **which replica served this
view**. There is a light and a dark theme.

| Tab | What it shows | Why it matters |
|---|---|---|
| **Overview** | 4 KPI cards (available, reserved, sold, orders), stock bars per SKU with search and a HOT badge, orders by status, recent orders with the replica that handled each | the whole system on one screen |
| **Shop** | a cart, "Buy now", "Reserve only" (a hold with a live countdown and "Pay now"), "Resend same key", and the exact API response | shows idempotency: the resend comes back **Identical** |
| **Orders** | pick any order: status, amount, which replicas handled it, the saga timeline with a **handover** badge when the other replica finished it, and "why these nodes" (our plan vs greedy) | shows the saga and the allocator explaining itself |
| **Allocation** | a read-only playground: change the cart or address and the plan updates as you type | shows the allocator without touching stock |
| **Reliability** | replica cards with heartbeats, all 5 invariants with their rules, and the failover tiles | answers "did a crash lose anything?" |

The **Failover & recovery** tiles:
* **Rescued**: orders started by one replica and finished by another (found from the
  audit log: more than one replica name in an order's events),
* **Abandoned holds released**: holds the reaper gave back,
* **Unknown payments settled**: "payment unknown" orders later settled by asking the provider,
* **Needing manual review**: stuck orders (turns amber),
* a list of the latest takeovers: order, from-status → to-status, *app1 → app2*. Click one
  to open its timeline.

After `make crash-demo` you can watch the counter go up live. That turns "trust me, it
recovers" into something you can see.

Colours: three colours from a palette checked for colour-blind safety. Every status has
an icon and a label, not colour alone.

---

## 13. Likely panel questions

**Q: Why not just `SELECT … FOR UPDATE` on the whole SKU?**
A: That's close to a global lock for a hot SKU. Row-level guarded updates plus buckets
let many buyers proceed at once.

**Q: What if Postgres goes down?**
A: Everything stops. No oversell, but no sales either. It's the single point of failure;
the fix is a managed HA Postgres. I listed it under "left out".

**Q: Can a hold leak forever?**
A: A `HELD` hold always expires (reaper). A `CHECKOUT` hold belongs to an order, and
every in-progress order has a lease that runs out, so recovery always picks it up. The
chaos run ends with `reserved = 0`.

**Q: What if the provider never answers about an unknown payment?**
A: The stock stays held and we keep asking, with backoff up to 30 s. That's deliberate:
releasing on a guess could leave a paying customer with nothing. With more time I'd add
an alert after N minutes and a manual-review queue.

**Q: The idempotency claim lasts 15 s but a retry waits up to 20 s. Can two handlers
run at once?**
A: Not while the first one is alive: it renews its claim every 5 s, so the retry waits for
its answer. Only a dead replica stops renewing, and then taking over is what we want.
Even if two did run, it would be safe: the handlers are keyed (UNIQUE key on orders and
holds), and a test runs exactly that race. Test for the renewal:
`test_a_slow_request_keeps_its_claim_so_a_retry_waits_instead_of_taking_over`.

**Q: What happens when a replica restarts in the middle of a sale?**
A: It used to re-run the whole `schema.sql` on start-up. Even `CREATE INDEX IF NOT
EXISTS` locks the table against writes before it notices the index exists, so a restart
under load made checkouts wait, and once it deadlocked with them (found on a Windows run:
the seed job, re-run by `docker compose start`, was the victim). Now the schema's
fingerprint is stored in a `schema_version` table and an unchanged schema is skipped:
no DDL, no table locks. Test: `test_restarting_replica_does_not_wait_for_running_checkouts`
(fails with the old behaviour). The chaos script also restarts only the killed replica.

**Q: Your lease is 15 s. What if a step takes longer?**
A: Another replica may start the same step. That's safe: the payment uses the same key,
and DB steps are compare-and-set, so only one writer's status change wins. The slower
one gets `LostLease` and stops.

**Q: Why not allocate after payment, as the brief lists?**
A: The order of steps is kept: reserve → pay → allocate → confirm. But I **choose** the
nodes when holding, so the units are already set aside. After payment, "allocate" just
confirms them. If I chose nodes after payment, the stock might be gone and I'd have to
refund. Holding at specific nodes is what makes "zero oversell" and "no refund needed"
both true.

**Q: Isn't the allocation search exponential?**
A: Yes in general (set cover is NP-hard), which is why it's **bounded**: 24 candidates,
at most 4 nodes, at most 20,000 checks. Real orders have 1–4 lines, so it finishes in
under a millisecond. Beyond the bound we fall back to the best plan found (never worse
than greedy).

**Q: Why do you trust your own checker?**
A: It's written separately from the app, compares two independent records (stock
counters vs holds/shipments), and also checks money against the **payment provider's**
ledger, which my app doesn't control.

**Q: What did you deliberately leave out?**
A: Re-planning at payment time, partial fulfilment, a real provider, Postgres HA, an
outbox for events, multi-currency. See DESIGN.md §7.

**Q: What else did you consider?**
A: See DECISIONS.md: Redis counters, a global lock, a workflow engine, an ILP solver,
React. Each one has why I said no and when I'd say yes.

**Q: How do I know your numbers are real?**
A: Run `make report`. Every number comes from a script, and CI reruns the tests and the
allocation gate on every push.

**Q: In the chaos run, why did some requests get a 502?**
A: For about a second after `kill -9`, nginx can still send a request to the dead replica
and answer 502 before marking it down. The client retries with the **same idempotency
key**, so a retry can never create a second order or a second charge. The checker proves
it: no request was lost, and every answer matches the database.

**Q: How do I know it doesn't only work on your demo data?**
A: Run it on other data: `DATA_SEED=999 bash harness/chaos.sh` for new random data, or
your own CSVs with `DATA_DIR=...`. Same 13 checks, and they passed on both. The loader
checks the CSVs first and points at the bad line.

**Q: What would break first at 10× load?**
A: The single Postgres primary (connections and WAL writes). Next steps: PgBouncer, more
buckets for hot SKUs, and moving the dashboard queries to a read replica.

---

## 14. Numbers to remember

* 1,219 units sellable across 50 SKUs; 205 nodes; 8 buckets on 5 hot SKUs
* 5,000 checkouts, kill -9 mid-run: **0 lost**, 500/500 replays identical
* allocation split rate **96% → 59%** (realistic), **99% → 0%** (traps), p95 < 0.5 ms
* hot SKU: **3.1–4.3×** throughput with 8 buckets (cloud-like disk; varies run to run)
* new data: sample CSVs (18 SKUs, 27 nodes) and seed 999 both **13/13 PASS**
* lease 15 s · hold 5 min · reaper every 1 s · recovery every 2 s · payment timeout 1.5 s
