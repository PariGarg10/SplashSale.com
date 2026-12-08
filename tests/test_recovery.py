"""Crash the saga at every step and check another replica finishes the job correctly."""
import pytest

from app import dashboard, db, faults
from app.faults import SimulatedCrash

from .conftest import FakeGateway, assert_invariants, recover_everything, seed, stock_of

NODES = [("W1", "warehouse", 10, 0)]


@pytest.mark.parametrize("point", ["before_charge", "after_charge", "before_allocate"])
@pytest.mark.parametrize("payment, final, sold", [
    ("charge", "CONFIRMED", 2),
    ("decline", "PAYMENT_DECLINED", 0),
    ("timeout_charged", "CONFIRMED", 2),
])
def test_crash_mid_saga_is_finished_by_another_replica(make_shop, point, payment, final, sold):
    if point == "before_allocate" and payment == "decline":
        pytest.skip("a declined order never reaches allocation")
    seed(NODES, [("A", 500)], [("A", "W1", 10, 0, 1)])
    gw = FakeGateway(payment)
    shop = make_shop(gw, replica="app1")

    faults.arm(point)
    crashed = crashes(lambda: shop.checkout("k1", lines=[("A", 2)]))
    if not crashed:   # a timed-out payment parks first; the crash then hits the recovery run
        crashed = crashes(lambda: recover_everything(gw, replica="app2"))
    assert crashed

    recover_everything(gw, replica="app3")       # a surviving replica's recovery worker

    order = db.fetch_one("SELECT * FROM orders")
    assert order["status"] == final
    assert stock_of("A", "W1")["reserved"] == 0     # nothing left held forever
    assert stock_of("A", "W1")["sold"] == sold
    assert gw.charge_calls <= 2 and len(gw.ledger) == 1   # one key, so charged at most once
    assert_invariants()


def crashes(fn) -> bool:
    try:
        fn()
    except SimulatedCrash:
        return True
    return False


def test_recovery_is_logged_with_the_replica_that_did_it(make_shop):
    seed(NODES, [("A", 500)], [("A", "W1", 10, 0, 1)])
    gw = FakeGateway("charge")
    shop = make_shop(gw, replica="app1")
    faults.arm("before_allocate")
    with pytest.raises(SimulatedCrash):
        shop.checkout("k1", lines=[("A", 1)])

    recover_everything(gw, replica="app2")

    events = db.fetch_all("SELECT to_status, replica FROM order_events ORDER BY id")
    assert [e["to_status"] for e in events] == ["PENDING", "PAID", "CONFIRMED"]
    assert events[-1]["replica"].startswith("app2/")


def test_dashboard_counts_the_rescued_order(make_shop):
    seed(NODES, [("A", 500)], [("A", "W1", 10, 0, 1)])
    gw = FakeGateway("charge")
    shop = make_shop(gw, replica="app1")
    shop.checkout("normal", lines=[("A", 1)])              # finished by app1 alone
    faults.arm("after_charge")
    assert crashes(lambda: shop.checkout("rescued", lines=[("A", 1)]))

    recover_everything(gw, replica="app2")

    rec = dashboard.recovery()
    assert rec["rescued"] == 1
    assert rec["recent"][0]["started_on"] == "app1" and rec["recent"][0]["by_replica"] == "app2"
