"""Checkout saga: charge the card, then allocate stock; undo earlier steps on failure.

    PENDING ──charged──▶ PAID ──allocate──▶ CONFIRMED
       │ declined          │ allocation broke (should never happen)
       ▼                   ▼
    PAYMENT_DECLINED    REFUND_PENDING ──refund──▶ REFUNDED
       │ timeout
       ▼
    PAYMENT_UNKNOWN ──ask provider──▶ PAID | PAYMENT_DECLINED | PAYMENT_FAILED

The order row is the saga log: its status says which step comes next, so any replica can
resume an order whose driver died. Steps are safe to repeat:
  * payment calls reuse one idempotency key per order, so the card is charged at most once;
  * database steps are compare-and-set on the status, so they apply at most once.
The original request and the recovery worker run the same code; there is no separate
"recovery mode" to get wrong.
"""
from __future__ import annotations

import logging
import time
import uuid

from psycopg import errors as pg_errors

from . import db, faults, metrics, orders, reservations
from .payments import CHARGED, DECLINED, PaymentGateway

log = logging.getLogger(__name__)


def new_owner(replica_id: str) -> str:
    """A lease owner token: unique per driver, readable in logs as '<replica>/<random>'."""
    return f"{replica_id}/{uuid.uuid4().hex[:6]}"


def backoff_s(attempts: int) -> float:
    return float(min(30, 2 ** attempts))


class SagaRunner:
    def __init__(self, gateway: PaymentGateway, replica_id: str, lease_s: int):
        self.gateway = gateway
        self.replica_id = replica_id
        self.lease_s = lease_s
        self._steps = {
            "PENDING": self._charge,
            "PAYMENT_UNKNOWN": self._reconcile,
            "PAID": self._allocate,
            "REFUND_PENDING": self._refund,
        }

    def drive(self, order_id, owner: str | None = None, wait_s: float = 20.0) -> str:
        """Move the order forward until the client can be answered.
        If another driver holds the lease, wait for it instead of competing."""
        owner = owner or new_owner(self.replica_id)
        deadline = time.monotonic() + wait_s
        while True:
            if orders.try_lease(order_id, owner, self.lease_s):
                return self.run(order_id, owner)
            current = orders.status(order_id)
            if current in orders.ANSWERABLE or time.monotonic() > deadline:
                return current
            time.sleep(0.1)

    def run(self, order_id, owner: str) -> str:
        """Run steps while we hold the lease. Returns the status we stopped at."""
        try:
            while True:
                order = orders.load(order_id)
                step = self._steps.get(order["status"])
                if step is None:            # terminal
                    return order["status"]
                if not step(order, owner):  # parked for a later retry
                    return orders.status(order_id)
        except orders.LostLease:
            log.info("lost lease on order %s", order_id)
            return orders.status(order_id)
        finally:
            orders.release_lease(order_id, owner)

    # --- steps. Each returns True to keep going, False when the order was parked. ------

    def _charge(self, order, owner) -> bool:
        faults.point("before_charge")
        result = self.gateway.charge(order["payment_key"], order["amount_minor"],
                                     order["payment_hint"])
        faults.point("after_charge")
        if result == CHARGED:
            self._move(order, owner, "PAID", "payment captured")
        elif result == DECLINED:
            self._fail(order, owner, "PAYMENT_DECLINED", "card declined; stock released")
        else:
            self._park(order, owner, "PAYMENT_UNKNOWN",
                       "payment timed out; stock stays held until the provider answers")
            return False
        return True

    def _reconcile(self, order, owner) -> bool:
        """Ask the provider what really happened. If it never saw the charge, void the key
        first, so a charge still in flight cannot land after we give the stock back."""
        key = order["payment_key"]
        state = self.gateway.lookup(key)
        if state == "not_found":
            state = self.gateway.void(key)

        if state == "charged":
            self._move(order, owner, "PAID", "reconciled: provider had charged the card")
        elif state == "declined":
            self._fail(order, owner, "PAYMENT_DECLINED", "reconciled: provider declined")
        elif state == "voided":
            self._fail(order, owner, "PAYMENT_FAILED", "reconciled: never charged; key voided")
        else:
            self._park(order, owner, "PAYMENT_UNKNOWN", "provider unreachable; will retry")
            return False
        return True

    def _allocate(self, order, owner) -> bool:
        faults.point("before_allocate")
        try:
            db.run_in_tx(lambda cur: self._sell_and_ship(cur, order, owner))
            metrics.ORDERS.labels("CONFIRMED").inc()
        except pg_errors.IntegrityError as exc:
            # The units were held for this order, so this should be impossible. If it does
            # happen, the customer has paid for stock we cannot ship: refund them.
            log.error("allocation failed for %s: %s", order["id"], exc)
            self._move(order, owner, "REFUND_PENDING", f"allocation failed: {exc.sqlstate}")
        return True

    def _refund(self, order, owner) -> bool:
        if self.gateway.refund(order["payment_key"]) != "refunded":
            self._park(order, owner, "REFUND_PENDING", "refund not confirmed; will retry")
            return False
        self._fail(order, owner, "REFUNDED", "payment refunded; stock released")
        return True

    # --- database side of each step ---------------------------------------------------

    def _sell_and_ship(self, cur, order, owner) -> None:
        orders.transition(cur, order, owner, "CONFIRMED", "stock allocated; order confirmed",
                          lease_s=self.lease_s)
        sold = reservations.commit(cur, order["reservation_id"])
        per_line: dict[tuple[str, str], int] = {}
        for item in sold:
            k = (item["node_id"], item["sku"])
            per_line[k] = per_line.get(k, 0) + item["qty"]
        cur.executemany(
            "INSERT INTO shipments (order_id, node_id, sku, qty) VALUES (%s, %s, %s, %s)",
            [(order["id"], node, sku, qty) for (node, sku), qty in sorted(per_line.items())],
        )

    def _move(self, order, owner, to, note) -> None:
        db.run_in_tx(lambda cur: orders.transition(cur, order, owner, to, note,
                                                   lease_s=self.lease_s))

    def _fail(self, order, owner, to, note) -> None:
        """End the order and give its stock back, in one transaction."""
        def tx(cur):
            orders.transition(cur, order, owner, to, note, lease_s=self.lease_s)
            reservations.release(cur, order["reservation_id"])
        db.run_in_tx(tx)
        metrics.ORDERS.labels(to).inc()

    def _park(self, order, owner, to, note) -> None:
        wait = backoff_s(order["attempts"])

        def tx(cur):
            orders.transition(cur, order, owner, to, note, lease_s=self.lease_s, retry_in_s=wait)
            if to == "PAYMENT_UNKNOWN" and orders.flag_if_stuck(cur, order["id"], owner):
                log.warning("order %s needs manual review: payment still unknown", order["id"])
        db.run_in_tx(tx)
