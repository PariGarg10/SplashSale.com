"""The checkout saga: every payment outcome, and undo on every failure path."""
import pytest
from psycopg import errors

from app import dashboard, metrics, orders, reservations
from app.errors import ReservationExpired, ReservationUnavailable

from .conftest import (
    FakeGateway,
    assert_invariants,
    expire_all_holds,
    recover_everything,
    seed,
    stock_of,
)

NODES = [("W1", "warehouse", 10, 0), ("W2", "warehouse", 40, 0)]
SKUS = [("A", 1250), ("B", 400)]
STOCK = [("A", "W1", 10, 0, 1), ("B", "W1", 10, 0, 1), ("A", "W2", 10, 0, 1)]


@pytest.fixture
def shop_with(make_shop):
    def build(script):
        seed(NODES, SKUS, STOCK)
        gw = FakeGateway(script)
        return make_shop(gw), gw
    return build


def test_charged_order_is_confirmed_and_shipped(shop_with):
    shop, gw = shop_with("charge")
    resp = shop.checkout("k1", lines=[("A", 2), ("B", 1)])

    assert resp.status == 201
    assert resp.body["status"] == "CONFIRMED"
    assert resp.body["amount_minor"] == 2 * 1250 + 400       # integer minor units
    assert resp.body["shipments"] == [{"node": "W1", "items": [{"sku": "A", "qty": 2},
                                                              {"sku": "B", "qty": 1}]}]
    assert stock_of("A", "W1") == {"available": 8, "reserved": 0, "sold": 2}
    assert_invariants()


def test_declined_payment_puts_stock_back(shop_with):
    # Worked example "payment declined".
    shop, _ = shop_with("decline")
    before = stock_of("A", "W1")

    resp = shop.checkout("k1", lines=[("A", 3)])

    assert (resp.status, resp.body["status"]) == (402, "PAYMENT_DECLINED")
    assert resp.body["shipments"] == []
    assert stock_of("A", "W1") == before
    assert_invariants()


def test_unknown_payment_keeps_stock_held(shop_with):
    # Worked example "payment unknown": do not release, do not confirm.
    shop, _ = shop_with("timeout")
    resp = shop.checkout("k1", lines=[("A", 3)])

    assert (resp.status, resp.body["status"]) == (202, "PAYMENT_UNKNOWN")
    assert stock_of("A", "W1")["reserved"] == 3
    assert_invariants()


def test_unknown_then_provider_says_charged_continues_to_confirmed(shop_with):
    shop, gw = shop_with("timeout_charged")
    shop.checkout("k1", lines=[("A", 3)])

    recover_everything(gw)

    order = _only_order()
    assert order["status"] == "CONFIRMED"
    assert stock_of("A", "W1") == {"available": 7, "reserved": 0, "sold": 3}
    assert_invariants()


def test_unknown_then_never_charged_voids_key_and_releases(shop_with):
    shop, gw = shop_with("timeout")
    shop.checkout("k1", lines=[("A", 3)])

    recover_everything(gw)

    order = _only_order()
    assert order["status"] == "PAYMENT_FAILED"
    assert gw.ledger[order["payment_key"]] == "voided"      # a late charge can no longer land
    assert stock_of("A", "W1") == {"available": 10, "reserved": 0, "sold": 0}
    assert_invariants()


def test_unknown_stays_unknown_while_provider_is_unreachable(shop_with):
    shop, gw = shop_with("timeout")
    shop.checkout("k1", lines=[("A", 3)])
    gw.reachable = False

    recover_everything(gw, rounds=3)

    order = _only_order()
    assert order["status"] == "PAYMENT_UNKNOWN" and order["attempts"] >= 2
    assert stock_of("A", "W1")["reserved"] == 3              # never released on a guess


def _review_events():
    from app import db
    return db.fetch_all("SELECT note FROM order_events WHERE note LIKE 'needs manual review%'")


def test_unknown_payment_is_flagged_for_review_after_10_checks(shop_with):
    shop, gw = shop_with("timeout")
    shop.checkout("k1", lines=[("A", 3)])
    gw.reachable = False

    recover_everything(gw, rounds=5)                      # 6 checks so far: not stuck yet
    assert _review_events() == [] and orders.count_stuck() == 0

    recover_everything(gw, rounds=8)                      # past 10 checks
    order = _only_order()
    assert order["status"] == "PAYMENT_UNKNOWN" and order["attempts"] >= orders.STUCK_ATTEMPTS
    assert len(_review_events()) == 1                     # flagged once, not on every retry
    assert metrics.STUCK_UNKNOWN._value.get() == 1        # what /metrics reports
    assert dashboard.recovery()["stuck"] == 1
    assert stock_of("A", "W1")["reserved"] == 3           # still never released on a guess

    gw.reachable = True                                   # provider is back: it keeps retrying
    recover_everything(gw)
    assert _only_order()["status"] == "PAYMENT_FAILED"
    assert orders.count_stuck() == 0 and stock_of("A", "W1")["reserved"] == 0


def test_unknown_payment_is_flagged_after_10_minutes(shop_with):
    from app import db
    shop, gw = shop_with("timeout")
    shop.checkout("k1", lines=[("A", 1)])
    gw.reachable = False
    db.fetch_one("UPDATE orders SET created_at = now() - interval '11 minutes' RETURNING id")

    recover_everything(gw, rounds=1)                      # only 2 checks, but 11 minutes old
    assert len(_review_events()) == 1 and orders.count_stuck() == 1


def test_allocation_failure_after_payment_refunds_and_releases(shop_with, monkeypatch):
    shop, gw = shop_with("charge")

    def broken_commit(cur, reservation_id):
        raise errors.CheckViolation("simulated corruption")
    monkeypatch.setattr(reservations, "commit", broken_commit)

    resp = shop.checkout("k1", lines=[("A", 1)])

    assert resp.status == 409
    assert resp.body["status"] == "REFUNDED"
    assert resp.body["error"] == "ALLOCATION_FAILED"
    assert resp.body["message"] == "payment refunded; stock could not be allocated"
    assert gw.ledger[f"order-{resp.body['order_id']}"] == "refunded"
    assert stock_of("A", "W1") == {"available": 10, "reserved": 0, "sold": 0}


def test_checkout_of_an_existing_reservation(shop_with):
    shop, _ = shop_with("charge")
    held = shop.reserve("cart", [("A", 2)], (0, 0)).body

    resp = shop.checkout("pay", reservation_id=held["reservation_id"])

    assert resp.body["status"] == "CONFIRMED"
    with pytest.raises(ReservationUnavailable):              # cannot be checked out twice
        shop.checkout("pay-again", reservation_id=held["reservation_id"])


def test_expired_reservation_cannot_be_checked_out(shop_with):
    shop, _ = shop_with("charge")
    held = shop.reserve("cart", [("A", 2)], (0, 0)).body
    expire_all_holds()

    with pytest.raises(ReservationExpired):
        shop.checkout("pay", reservation_id=held["reservation_id"])


def _only_order():
    from app import db
    rows = db.fetch_all("SELECT * FROM orders")
    assert len(rows) == 1
    return rows[0]
