# Decision records

For each big choice: what I picked, what else I looked at, why I said no to it, and what
would make me change my mind. Short on purpose; DEFENCE.md has the long explanations.

---

## D1. Postgres row locks, not a global lock or Redis

**Picked:** one guarded `UPDATE stock … WHERE available >= qty` per row, plus a
`CHECK` constraint that makes overselling impossible even if the code has a bug.

**Also looked at**
* *One global lock (or one lock per SKU):* simple, but every buyer of every product
  waits in one line. Fails the "no global lock" rule.
* *Redis counters (`DECRBY`):* very fast, but the stock then lives in two places
  (Redis and the order database). A crash between them leaves them disagreeing, and
  I'd need a second system to reconcile them.
* *SERIALIZABLE isolation everywhere:* correct, but under load it fails many
  transactions with retry errors. Row locks give the same safety with no retry storm.

**I'd change my mind if** one Postgres primary could not keep up with the writes. Then I'd
split stock by SKU across shards. Each check still touches one row, so it shards cleanly.

---

## D2. Hot SKUs: split the row into buckets

**Picked:** hot SKUs keep stock in 8 rows ("buckets"). A buyer grabs any free bucket
with `SKIP LOCKED`.

**Also looked at**
* *A queue per hot SKU (one worker sells in order):* fair, but adds a queue, a worker,
  and a second way of doing everything.
* *Optimistic version numbers:* under heavy contention most tries fail and retry, which
  is worse than waiting.

**Trade-off I accept:** with little stock left, a buyer may need units from several
buckets. The slow path handles that, and it runs only near sell-out.

**I'd change my mind if** buckets had to be tuned by hand too often. Then I'd split them
automatically when lock wait time goes up (listed under "another week").

---

## D3. Saga with the order row as the log, not a workflow engine

**Picked:** the order's `status` column is the saga state. Each step is a compare-and-set
update. Any replica can take over a stuck order through a lease.

**Also looked at**
* *Temporal or a similar workflow engine:* does this well, but it's one more cluster to
  run and explain, and it's too heavy for four steps.
* *Two-phase commit with the payment provider:* providers don't support it.
* *A message queue between steps:* adds "at least once" delivery problems and still needs
  the same idempotency work.

**I'd change my mind if** the flow grew to many steps with branches (returns, partial
shipments). A workflow engine pays off at that size.

---

## D4. "Unknown" payments: look up, never guess

**Picked:** after a timeout, ask the provider about the same idempotency key. If it still
doesn't know, void it, then look up again. Never release stock and never retry the charge
blindly.

**Also looked at**
* *Treat a timeout as a failure:* the customer may be charged with no order. That's the
  worst outcome.
* *Treat a timeout as a success:* we'd ship unpaid goods.

**Cost:** units stay held while the provider can't be reached. I accept that: being slow is
better than being wrong with money.

---

## D5. Allocation: small exhaustive search with a budget, not greedy and not an ILP solver

**Picked:** try every set of 1 to 4 nodes from the 24 best candidates and stop after
20,000 checks. Start from the greedy answer, so we can never do worse than greedy.

**Also looked at**
* *Greedy (nearest node first):* fast, but splits 96% of realistic multi-item carts in my
  benchmark.
* *An ILP solver (OR-Tools, PuLP):* gives the exact best answer, but it's a big
  dependency, its run time is hard to predict, and it's harder to explain line by line.

**Proof it's good enough:** a property test compares it with brute force on random
small networks. On the benchmark p95 is under 0.5 ms.

**Parcels before kilometres.** Plans are compared by (parcels, km, node ids), so one more
parcel always loses, whatever km it saves. Measured cost: 3% *less* km on realistic carts,
51% *more* on trap carts. Each parcel has a fixed handling and carrier cost and the
customer gets one box, and the brief ranks shipments first. Considered: a guardrail that
rejects a 1-parcel plan more than X% longer than the best 2-parcel plan. Left out because
X is a business number, not mine to guess.

**I'd change my mind if** carts got large (20+ items) or costs got complex (carrier rates,
capacity). Then a solver with a time limit wins.

---

## D6. Idempotency keys in Postgres, backed by UNIQUE keys on the work

**Picked:** an `idempotency_keys` table (claim, request-body hash, stored response) in the
same Postgres as the orders. A request runs as **three separate transactions**:
1. **claim** the key (`IN_PROGRESS`, with a 15 s lease),
2. **do the work** (reserve / checkout, each in its own transactions),
3. **store** the response (`DONE`).

A crash can land between any two of them. What actually stops duplicates is that the work
itself is keyed: `orders.idempotency_key` and `reservations.idempotency_key` are `UNIQUE`.
So when a retry takes over an expired claim and runs the handler again, the handler
*finds* the order the first attempt created instead of making a second one. The key table
gives fast replays and the 422-on-different-body check; the `UNIQUE` keys are the
guarantee. (Tested: `test_two_replicas_retry_after_the_owner_died_one_order`, at every
crash point.)

**Also looked at**
* *One transaction around claim + work + response:* can't work, because the payment call
  is in the middle, and you can't roll back a charge.
* *Redis with a TTL:* the key and the order live in two systems and can disagree after a
  crash.
* *Keys in nginx or an API gateway:* the gateway can't know whether the work finished.

---

## D7. Plain HTML/JS dashboard, no React

**Picked:** one HTML file, one CSS file, one JS file, refreshed every 2 seconds.

**Why:** no build step, nothing to install, and every line is easy to read. The dashboard
shows the system; it isn't the product.

**I'd change my mind if** the UI had many interactive screens or several developers.

---

## D8. Proof as code: harness, checker, report, CI

**Picked:** every claim in the README comes from a script (`make report` runs them all
and writes `harness/out/report.html`). CI runs lint, the tests, and an allocation gate on
every push.

**Why:** a number backed by a command anyone can rerun is much stronger than a number in a
README. The invariant checker is written separately from the app on purpose, so it can't
share the app's bugs.

---

## D9. Keep a running request's idempotency claim alive

**Problem:** a claim lasted 15 s, but a retry waits up to 20 s. A slow request (say, a
payment provider taking its time) could lose its claim while still running, and the
retry would start a second handler.

**Picked:** the running request renews its claim every 5 s (a third of the lease) from a
small background thread, and stops as soon as it finishes. A replica that dies stops
renewing, so its claim still runs out after 15 s and a retry takes over, as before.

**Also looked at**
* *A claim longer than the longest wait (say 30 s):* one constant, no thread. But then a
  dead replica's key stays blocked for 30 s, and "longest wait" is a guess that breaks the
  day a step gets slower.
* *Leave it:* it was already safe (handlers are keyed, and a test runs two handlers on one
  key), but a second handler is wasted work and a confusing log line.

**Test:** `test_a_slow_request_keeps_its_claim_so_a_retry_waits_instead_of_taking_over`:
the lease is shortened to 0.6 s, the handler takes 1.5 s, and the retry still gets the
first answer with the handler run once. Without renewal the test fails.

