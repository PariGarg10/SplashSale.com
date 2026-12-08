"""Try to break the design: random buyers, random payment outcomes, holds expiring, and
replicas crashing at random saga steps, all at once. Afterwards stock must balance and
the money must add up exactly."""
import random
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import db, faults
from app.errors import AppError
from app.faults import SimulatedCrash

from .conftest import FakeGateway, assert_invariants, expire_all_holds, recover_everything, seed

SKUS = [(f"S{i}", 100 + i) for i in range(6)]
NODES = [(f"N{i}", "warehouse" if i < 2 else "store", i * 7, i * 3) for i in range(8)]


@pytest.mark.parametrize("seed_value", [1, 2, 3, 4, 5])
def test_random_load_with_crashes_keeps_stock_and_money_exact(make_shop, seed_value):
    rng = random.Random(seed_value)
    stock = [(sku, node, rng.randint(0, 6), rng.randint(0, 1), rng.choice([1, 1, 4]))
             for sku, _ in SKUS for node, *_ in NODES]
    seed(NODES, SKUS, stock)
    outcomes = ["charge"] * 8 + ["decline", "timeout", "timeout_charged"]
    gw = FakeGateway(lambda key: random.Random(key).choice(outcomes))
    replicas = [make_shop(gw, replica=f"app{i}") for i in (1, 2)]

    def buyer(i):
        shop = replicas[i % 2]
        lines = [(sku, rng.randint(1, 2)) for sku, _ in rng.sample(SKUS, rng.randint(1, 3))]
        try:
            if i % 5 == 0:     # an abandoned cart
                shop.reserve(f"cart-{i}", lines, (0, 0))
            else:
                shop.checkout(f"buy-{i}", lines=lines, ship_to=(rng.randint(0, 50), 0))
        except (AppError, SimulatedCrash):
            pass

    for round_no in range(4):
        faults.arm(rng.choice([None, "before_charge", "after_charge", "before_allocate"]))
        with ThreadPoolExecutor(12) as pool:
            list(pool.map(buyer, range(round_no * 40, round_no * 40 + 40)))
        faults.arm(None)

    expire_all_holds()
    recover_everything(gw, replica="app3", rounds=20)

    assert_invariants()
    leftovers = db.fetch_one("SELECT COALESCE(SUM(reserved), 0)::int AS n FROM stock")["n"]
    assert leftovers == 0

    # Money: every confirmed order was charged exactly its amount, and nobody else was.
    confirmed = {r["payment_key"]: r["amount_minor"] for r in db.fetch_all(
        "SELECT payment_key, amount_minor FROM orders WHERE status = 'CONFIRMED'")}
    assert set(confirmed) == gw.captured()
    assert sum(confirmed.values()) == sum(gw.amounts[k] for k in gw.captured())
    active = db.fetch_one("SELECT COUNT(*)::int AS n FROM orders WHERE status IN "
                          "('PENDING', 'PAID', 'PAYMENT_UNKNOWN', 'REFUND_PENDING')")["n"]
    assert active == 0
