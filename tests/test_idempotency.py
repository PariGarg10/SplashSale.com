"""Idempotency keys: replays, concurrent retries, key misuse, and take-over after a crash."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import db, faults, idempotency
from app.errors import IdempotencyKeyReused, MissingIdempotencyKey
from app.faults import SimulatedCrash
from app.saga import SagaRunner
from app.workers import Workers

from .conftest import (
    FakeGateway,
    assert_invariants,
    expire_all_leases,
    order_count,
    recover_everything,
    seed,
)

NODES = [("W1", "warehouse", 10, 0)]
BODY = {"lines": [{"sku": "A", "qty": 1}]}


@pytest.fixture
def shop(make_shop, gateway):
    seed(NODES, [("A", 999)], [("A", "W1", 50, 0, 1)])
    return make_shop(gateway)


def call(shop, key, body=BODY, owner="app1/t"):
    lines = [(line["sku"], line["qty"]) for line in body["lines"]]
    return idempotency.execute("checkout", key, body, owner,
                               lambda: shop.checkout(key, lines=lines))


def test_replay_returns_the_original_response(shop):
    first = call(shop, "k-77")
    again = call(shop, "k-77")
    assert again == first
    assert order_count() == 1


def test_retry_while_first_call_is_running_gets_the_same_order(shop):
    # Worked example "idempotent replay": ten copies of one request at the same moment.
    with ThreadPoolExecutor(10) as pool:
        responses = list(pool.map(lambda i: call(shop, "k-77", owner=f"app{i % 2}/t{i}"), range(10)))

    assert len({(r.status, r.body["order_id"]) for r in responses}) == 1
    assert order_count() == 1
    assert_invariants()


def test_same_key_with_a_different_body_is_rejected(shop):
    call(shop, "k-1")
    with pytest.raises(IdempotencyKeyReused):
        call(shop, "k-1", {"lines": [{"sku": "A", "qty": 2}]})


def test_missing_key_is_rejected(shop):
    with pytest.raises(MissingIdempotencyKey):
        call(shop, None)


def test_business_errors_are_stored_too(shop):
    big = {"lines": [{"sku": "A", "qty": 99}]}
    first = call(shop, "too-many", big)
    assert first.status == 409
    assert call(shop, "too-many", big) == first


def test_retry_takes_over_after_the_first_replica_died(shop):
    faults.arm("before_response")               # die after the order is done, before replying
    with pytest.raises(SimulatedCrash):
        call(shop, "k-9", owner="app1/dead")

    row = db.fetch_one("SELECT state FROM idempotency_keys WHERE key = 'k-9'")
    assert row["state"] == "IN_PROGRESS"        # exactly what kill -9 would leave behind

    expire_all_leases()
    resp = call(shop, "k-9", owner="app2/alive")

    assert resp.status == 201
    assert order_count() == 1                   # the retry found the order, did not make one


@pytest.mark.parametrize("crash_at", faults.POINTS)
def test_two_replicas_retry_after_the_owner_died_one_order(make_shop, gateway, crash_at):
    # The first owner dies at any point; app2 and app3 then retry the same key at the
    # same moment. Both must get the same answer, and only one order and charge may exist.
    seed(NODES, [("A", 999)], [("A", "W1", 50, 0, 1)])
    faults.arm(crash_at)
    with pytest.raises(SimulatedCrash):
        call(make_shop(gateway, "app1"), "k-race", owner="app1/dead")
    expire_all_leases()                          # the dead owner's claim and lease run out

    replicas = [make_shop(gateway, "app2"), make_shop(gateway, "app3")]
    start = threading.Barrier(2)

    def retry(i):
        start.wait()                             # release both retries together
        return call(replicas[i], "k-race", owner=f"app{i + 2}/retry")

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(retry, range(2))

    assert first == second and first.status == 201
    assert order_count() == 1
    assert len(gateway.captured()) == 1          # the card was charged once
    assert_invariants()


def test_replayed_202_stays_202_and_the_order_has_the_final_status(make_shop):
    # Documented API behaviour: a replay returns the ORIGINAL answer, even after the
    # order has settled. Clients poll GET /orders/{id} for the final status.
    seed(NODES, [("A", 999)], [("A", "W1", 50, 0, 1)])
    gw = FakeGateway("timeout_charged")         # charged, but the caller only sees a timeout
    first = call(make_shop(gw), "k-202")
    assert (first.status, first.body["status"]) == (202, "PAYMENT_UNKNOWN")

    recover_everything(gw)                      # the provider is asked; the order settles

    assert call(make_shop(gw), "k-202") == first
    final = db.fetch_one("SELECT status FROM orders WHERE id = %s", (first.body["order_id"],))
    assert final["status"] == "CONFIRMED"


def test_cleanup_deletes_only_old_finished_keys(clean):
    """DONE keys past 24 h go; fresh ones and IN_PROGRESS ones (whatever their age) stay."""
    def add(key, state, hours_old):
        db.fetch_one(
            """INSERT INTO idempotency_keys (scope, key, request_hash, state, created_at)
               VALUES ('checkout', %s, 'h', %s, now() - make_interval(hours => %s)) RETURNING key""",
            (key, state, hours_old))
    add("old-done", "DONE", 25)
    add("fresh-done", "DONE", 1)
    add("old-running", "IN_PROGRESS", 25)
    for i in range(2500):                     # more than one batch
        add(f"bulk-{i}", "DONE", 30)

    deleted = Workers(SagaRunner(FakeGateway(), "app1", 15), 1, 1, key_retention_h=24).cleanup_once()

    left = {r["key"] for r in db.fetch_all("SELECT key FROM idempotency_keys")}
    assert deleted == 2501
    assert left == {"fresh-done", "old-running"}


def test_retry_after_cleanup_still_finds_the_same_order(shop):
    """Once its stored answer is deleted, a late retry runs the handler again. The handler
    finds the order the key already made (the key is UNIQUE on orders), so no second order."""
    first = call(shop, "late")
    db.fetch_all("DELETE FROM idempotency_keys RETURNING key")

    again = call(shop, "late", owner="app2/t")

    assert again.body["order_id"] == first.body["order_id"]
    assert order_count() == 1


def test_a_slow_request_keeps_its_claim_so_a_retry_waits_instead_of_taking_over(clean, monkeypatch):
    """The claim lease is shorter than this handler. Renewals keep it alive, so the retry
    waits for the first answer instead of running the handler a second time."""
    monkeypatch.setattr(idempotency, "CLAIM_LEASE_S", 0.6)   # renewed every 0.2 s
    calls = []

    def slow():
        calls.append(1)
        time.sleep(1.5)                                     # 2.5 leases long
        return idempotency.Response(201, {"n": len(calls)})

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(idempotency.execute, "checkout", "slow", {}, "app1/t", slow)
        time.sleep(0.9)                                     # first lease would be over by now
        second = pool.submit(idempotency.execute, "checkout", "slow", {}, "app2/t", slow)
        assert first.result() == second.result() == idempotency.Response(201, {"n": 1})
    assert len(calls) == 1
