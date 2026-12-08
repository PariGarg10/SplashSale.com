"""Losing every stock race is not "sold out": while stock exists the answer is 503 BUSY,
which is not stored against the key, so a retry with the same key gets the units."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import db, idempotency, inventory
from app.errors import Busy

from .conftest import assert_invariants, seed

NODES = [("W1", "warehouse", 10, 0), ("S9", "store", 400, 0)]


@pytest.fixture
def shop(make_shop, gateway):
    seed(NODES, [("A", 999)], [("A", "W1", 20, 0, 1), ("A", "S9", 500, 0, 1)])
    return make_shop(gateway)


def reserve(shop, key, qty=1, owner="app1/t"):
    return idempotency.execute("reservations", key, {"qty": qty}, owner,
                               lambda: shop.reserve(key, [("A", qty)], (0, 0)))


def test_losing_every_race_while_stock_exists_is_busy_and_retryable(shop, monkeypatch):
    real_hold = inventory.hold

    def always_beaten(cur, sku, node_id, qty):
        raise inventory.Shortage(sku, node_id)
    monkeypatch.setattr(inventory, "hold", always_beaten)

    with pytest.raises(Busy) as busy:
        reserve(shop, "k1")
    assert busy.value.status == 503 and busy.value.retry_after_s == 1
    assert db.fetch_one("SELECT COUNT(*)::int AS n FROM idempotency_keys")["n"] == 0  # not stored

    monkeypatch.setattr(inventory, "hold", real_hold)
    assert reserve(shop, "k1").status == 201          # same key, runs again, gets the unit


def test_losing_the_race_for_the_last_units_is_still_409(shop, monkeypatch):
    def everything_sold_meanwhile(cur, sku, node_id, qty):
        db.fetch_all("UPDATE stock SET sold = on_hand - safety RETURNING sku")  # other buyers
        raise inventory.Shortage(sku, node_id)
    monkeypatch.setattr(inventory, "hold", everything_sold_meanwhile)

    resp = reserve(shop, "k2")

    assert resp.status == 409 and resp.body["error"] == "OUT_OF_STOCK"


def test_crowd_on_a_hot_node_never_gets_409_while_another_node_has_plenty(shop):
    """60 buyers want the near warehouse's 20 units; the far store has 500 more."""
    results, lock = [], threading.Lock()

    def buyer(i):
        for _ in range(20):                           # a client retrying BUSY with the same key
            try:
                resp = reserve(shop, f"b{i}", owner=f"app{i % 2 + 1}/t")
                break
            except Busy:
                continue
        with lock:
            results.append(resp.status)

    with ThreadPoolExecutor(60) as pool:
        list(pool.map(buyer, range(60)))

    assert results.count(201) == 60, results
    assert_invariants()
