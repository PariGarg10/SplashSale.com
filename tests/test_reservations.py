"""Holds, expiry, and the no-oversell guarantee under real concurrency."""
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from psycopg import errors

from app import db, inventory
from app.errors import AppError
from app.saga import SagaRunner
from app.workers import Workers

from .conftest import assert_invariants, expire_all_holds, order_count, seed, stock_of

NODES = [("W1", "warehouse", 10, 0), ("W2", "warehouse", 40, 0), ("S7", "store", 5, 0)]


def test_hold_then_expire_returns_stock_without_any_api_call(make_shop, gateway):
    # Worked example "hold and expiry".
    seed(NODES, [("A", 1000)], [("A", "W1", 10, 0, 1)])
    shop = make_shop(gateway)

    shop.reserve("cart-1", [("A", 3)], (0, 0))
    assert stock_of("A", "W1") == {"available": 7, "reserved": 3, "sold": 0}

    expire_all_holds()
    Workers(shop.runner, 1, 1).reap_once()      # what the background reaper does every second
    assert stock_of("A", "W1") == {"available": 10, "reserved": 0, "sold": 0}
    assert_invariants()


def test_last_unit_goes_to_exactly_one_buyer(make_shop, gateway):
    # Worked example "last-unit race", with two shops standing in for two replicas.
    seed(NODES, [("B", 500)], [("B", "W1", 1, 0, 1)])
    replica1, replica2 = make_shop(gateway, "app1"), make_shop(gateway, "app2")

    with ThreadPoolExecutor(2) as pool:
        codes = sorted(pool.map(
            lambda args: _status(lambda: args[0].checkout(args[1], lines=[("B", 1)])),
            [(replica1, "buyer-1"), (replica2, "buyer-2")]))

    assert codes == [201, 409]
    assert stock_of("B", "W1")["sold"] == 1
    assert_invariants()


def test_many_buyers_never_oversell(make_shop, gateway):
    seed(NODES, [("A", 100)], [("A", "W1", 30, 0, 1), ("A", "W2", 20, 2, 1)])
    shop = make_shop(gateway)

    def buy(i):
        return _status(lambda: shop.reserve(f"k{i}", [("A", 1)], (0, 0)))

    with ThreadPoolExecutor(40) as pool:
        codes = list(pool.map(buy, range(200)))

    assert codes.count(201) == 48          # 30 + (20 - 2 safety)
    assert stock_of("A", "W2")["available"] == 0
    assert_invariants()


def test_hot_sku_buckets_hold_exactly_the_stock(make_shop, gateway):
    seed(NODES, [("HOT", 100)], [("HOT", "W1", 100, 4, 8)])
    shop = make_shop(gateway)

    def buy(i):
        return _status(lambda: shop.reserve(f"h{i}", [("HOT", 1 + i % 3)], (0, 0)))

    with ThreadPoolExecutor(48) as pool:
        list(pool.map(buy, range(150)))

    s = stock_of("HOT", "W1")
    assert s["reserved"] + s["available"] == 96
    assert s["available"] < 3                 # sold out except for an odd unit or two
    assert_invariants()


def test_a_large_line_spans_several_buckets(make_shop, gateway):
    seed(NODES, [("HOT", 100)], [("HOT", "W1", 16, 0, 8)])   # 2 units per bucket
    shop = make_shop(gateway)
    shop.reserve("big", [("HOT", 11)], (0, 0))
    assert stock_of("HOT", "W1") == {"available": 5, "reserved": 11, "sold": 0}


def test_check_constraint_is_the_last_line_of_defence(clean):
    seed(NODES, [("A", 100)], [("A", "S7", 3, 2, 1)])
    with pytest.raises(errors.CheckViolation):
        with db.transaction() as cur:
            cur.execute("UPDATE stock SET reserved = 2 WHERE sku = 'A' AND node_id = 'S7'")


# Simulates a bug: the guarded UPDATE without its "available >= qty" check.
_UNGUARDED = """
    UPDATE stock SET reserved = reserved + %(qty)s
    WHERE sku = %(sku)s AND node_id = %(node)s
    RETURNING bucket
"""


def test_check_violation_in_hold_becomes_shortage(clean, monkeypatch):
    seed(NODES, [("A", 100)], [("A", "W1", 3, 0, 1)])
    monkeypatch.setattr(inventory, "_SKIP_BUSY", _UNGUARDED)

    with db.transaction() as cur:
        with pytest.raises(inventory.Shortage):
            inventory.hold(cur, "A", "W1", 5)          # 5 > 3 on hand: the CHECK fires
        cur.execute("SELECT 1 AS ok")                  # the transaction is still usable
        assert cur.fetchone()["ok"] == 1
    assert stock_of("A", "W1") == {"available": 3, "reserved": 0, "sold": 0}


def test_check_violation_at_checkout_is_never_a_500(make_shop, gateway, monkeypatch):
    """The CHECK fires on every try while stock still exists: the answer is a retryable
    503 BUSY (never a 500), nothing is charged and nothing stays held."""
    seed(NODES, [("A", 100)], [("A", "W1", 3, 0, 1)])
    shop = make_shop(gateway)
    real_hold = inventory._hold

    def overshoot(cur, sku, node_id, qty):           # the planner asked for 1; the "bug" takes 9
        return real_hold(cur, sku, node_id, qty + 8)
    monkeypatch.setattr(inventory, "_SKIP_BUSY", _UNGUARDED)
    monkeypatch.setattr(inventory, "_hold", overshoot)

    assert _status(lambda: shop.checkout("k1", lines=[("A", 1)])) == 503
    assert order_count() == 0 and not gateway.captured()
    assert stock_of("A", "W1") == {"available": 3, "reserved": 0, "sold": 0}


def test_expiry_racing_checkout_never_double_counts(make_shop, gateway):
    seed(NODES, [("A", 100)], [("A", "W1", 50, 0, 1)])
    shop = make_shop(gateway)
    ids = [shop.reserve(f"r{i}", [("A", 1)], (0, 0)).body["reservation_id"] for i in range(30)]
    # Make the holds run out right now, while checkouts and the reaper race for them.
    db.fetch_all("UPDATE reservations SET expires_at = now() + interval '40 milliseconds' "
                 "RETURNING id")
    reaper = Workers(SagaRunner(gateway, "app2", 15), 1, 1)

    def checkout(i):     # 201 (won the race) and 410 (expired first) are both fine
        return _status(lambda: shop.checkout(f"c{i}", reservation_id=ids[i]))

    with ThreadPoolExecutor(16) as pool:
        futures = [pool.submit(checkout, i) for i in range(30)] + \
                  [pool.submit(reaper.reap_once) for _ in range(5)]
        codes = [f.result() for f in futures[:30]]
        for f in futures[30:]:
            f.result()

    assert set(codes) <= {201, 410}

    reaper.reap_once()
    assert stock_of("A", "W1")["reserved"] == 0
    assert_invariants()


def _status(call):
    """Status code of a Shop call, whether it returned or raised a business error."""
    try:
        return call().status
    except AppError as exc:
        return exc.status


def test_restarting_replica_does_not_wait_for_running_checkouts(clean):
    """Re-applying the schema used to run CREATE INDEX IF NOT EXISTS, which locks the table
    against writes even when the index exists. Now an unchanged schema is skipped, so a
    replica (or the seed job) starting mid-sale never waits for, or deadlocks with, orders."""
    seed(NODES, [("A", 100)], [("A", "W1", 3, 0, 1)])
    with db.pool().connection() as writer:
        writer.autocommit = False
        writer.execute("INSERT INTO idempotency_keys (scope, key, request_hash, state) "
                       "VALUES ('checkout', 'k', 'h', 'IN_PROGRESS')")   # a checkout mid-transaction
        started = time.monotonic()
        with db.transaction() as cur:
            cur.execute("SET LOCAL lock_timeout = '1s'")
            assert db.ensure_schema(cur) is False                        # already applied: skipped
        assert time.monotonic() - started < 1
        writer.rollback()
