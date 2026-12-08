"""The two write use-cases behind the HTTP API: hold a cart, and check it out.

Both are keyed by the client's Idempotency-Key, so running one twice with the same key
finds what the first run created instead of creating it again.
"""
from __future__ import annotations

from . import allocation, db, faults, inventory, metrics, orders, reservations
from .errors import Busy, OutOfStock
from .idempotency import Response
from .saga import SagaRunner, new_owner

PLAN_ATTEMPTS = 6   # re-plan this many times if other buyers take the stock we planned on


class Shop:
    def __init__(self, runner: SagaRunner, ttl_s: int, allow_payment_hint: bool = False):
        self.runner = runner
        self.ttl_s = ttl_s
        self.allow_payment_hint = allow_payment_hint

    def reserve(self, key: str, lines, ship_to) -> Response:
        row = self._plan_and_hold(
            lambda cur: reservations.create(cur, key=f"r:{key}", lines=lines,
                                            ship_to=ship_to, ttl_s=self.ttl_s),
            lines, ship_to)
        metrics.RESERVATIONS.labels("held").inc()
        metrics.SHIPMENTS.observe(row["plan"]["shipments"])
        return Response(201, reservations.to_json(row))

    def checkout(self, key: str, *, reservation_id=None, lines=None, ship_to=(0.0, 0.0),
                 payment_hint: str | None = None) -> Response:
        owner = new_owner(self.runner.replica_id)
        hint = payment_hint if self.allow_payment_hint else None

        def open_order(cur):
            existing = orders.find_by_key(cur, key)
            if existing:
                return existing["id"]
            if reservation_id is not None:
                held = reservations.start_checkout(cur, reservation_id)
            else:   # one-step checkout: hold and check out in the same transaction
                held = reservations.create(cur, key=f"c:{key}", lines=lines, ship_to=ship_to,
                                           ttl_s=self.ttl_s, status="CHECKOUT")
            return orders.create(cur, key=key, reservation_id=held["id"],
                                 amount_minor=_price(cur, held["lines"]), owner=owner,
                                 lease_s=self.runner.lease_s, payment_hint=hint)

        order_id = self._plan_and_hold(open_order, lines, ship_to)
        self.runner.drive(order_id, owner=owner)
        faults.point("before_response")
        body = orders.view(order_id)
        if body["status"] == "REFUNDED":   # an error answer: say so in the usual shape
            body = {"error": "ALLOCATION_FAILED",
                    "message": "payment refunded; stock could not be allocated", **body}
        return Response(orders.http_status(body["status"]), body)

    def _plan_and_hold(self, fn, lines=None, ship_to=None):
        """Run fn in a transaction; if stock moved between planning and holding, re-plan.

        Losing the race on every try does not mean sold out: under heavy load other buyers
        can keep taking the exact rows we planned on while another node still has stock.
        So after the last try we look again. If some plan still covers the cart, the answer
        is 503 BUSY (retry with the same key), not a 409 that would be stored for good."""
        def counted(cur):
            try:
                return fn(cur)
            except inventory.Shortage:
                metrics.STOCK_RACES.inc()
                raise
        try:
            return db.run_in_tx(counted, retry_on=(inventory.Shortage,), attempts=PLAN_ATTEMPTS)
        except inventory.Shortage as exc:
            if lines and _still_coverable(lines, ship_to):
                metrics.BUSY.inc()
                raise Busy("stock is changing fast; retry with the same Idempotency-Key") from None
            metrics.RESERVATIONS.labels("out_of_stock").inc()
            raise OutOfStock(f"not enough stock for {exc.sku}", sku=exc.sku) from None
        except OutOfStock:
            metrics.RESERVATIONS.labels("out_of_stock").inc()
            raise


def _still_coverable(lines, ship_to) -> bool:
    """Fresh read: could some plan cover this cart right now?"""
    need = allocation.merge_lines(lines)
    with db.transaction() as cur:
        nodes = reservations.candidate_nodes(cur, need, ship_to)
    return allocation.best_plan(need, nodes) is not None


def _price(cur, lines: list[dict]) -> int:
    """Order total in minor units (integers only: no floats near money)."""
    cur.execute("SELECT id, price_minor FROM skus WHERE id = ANY(%s)",
                ([line["sku"] for line in lines],))
    price = {r["id"]: r["price_minor"] for r in cur.fetchall()}
    return sum(price[line["sku"]] * line["qty"] for line in lines)
