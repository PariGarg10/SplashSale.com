"""Order rows: creation, leases, guarded status changes, and the HTTP view of an order.

Lease = "replica X is driving this order until time T". Only the lease owner may change
the status, and every change is a compare-and-set on (status, lease_owner). If a replica
dies, its lease runs out and another replica takes the order over.
"""
from __future__ import annotations

import uuid

from . import db

ACTIVE = ("PENDING", "PAID", "PAYMENT_UNKNOWN", "REFUND_PENDING")
TERMINAL = ("CONFIRMED", "PAYMENT_DECLINED", "PAYMENT_FAILED", "REFUNDED")
# States the client can be answered with. PAYMENT_UNKNOWN gets "202, still working".
ANSWERABLE = TERMINAL + ("PAYMENT_UNKNOWN",)

# A PAYMENT_UNKNOWN order that is still unknown after this many checks, or this long,
# gets flagged for a human. It keeps retrying: we never decide about money on a guess.
STUCK_ATTEMPTS = 10
STUCK_AFTER_S = 600
REVIEW_NOTE = "needs manual review"
_STUCK = f"""o.status = 'PAYMENT_UNKNOWN'
             AND (o.attempts >= {STUCK_ATTEMPTS}
                  OR o.created_at < now() - interval '{STUCK_AFTER_S} seconds')"""

HTTP_STATUS = {
    "CONFIRMED": 201,
    "PAYMENT_DECLINED": 402,
    "PAYMENT_FAILED": 402,
    "REFUNDED": 409,
}


class LostLease(Exception):
    """Another replica took this order over; stop working on it."""


def create(cur, *, key: str, reservation_id, amount_minor: int, owner: str, lease_s: int,
           payment_hint: str | None = None) -> uuid.UUID:
    order_id = uuid.uuid4()
    cur.execute(
        """
        INSERT INTO orders (id, idempotency_key, reservation_id, status, amount_minor,
                            payment_key, payment_hint, lease_owner, lease_until)
        VALUES (%s, %s, %s, 'PENDING', %s, %s, %s, %s, now() + make_interval(secs => %s))
        """,
        (order_id, key, reservation_id, amount_minor, f"order-{order_id}", payment_hint,
         owner, lease_s),
    )
    _log(cur, order_id, None, "PENDING", "order created", owner)
    return order_id


def find_by_key(cur, key: str) -> dict | None:
    cur.execute("SELECT * FROM orders WHERE idempotency_key = %s", (key,))
    return cur.fetchone()


def load(order_id) -> dict | None:
    return db.fetch_one("SELECT * FROM orders WHERE id = %s", (order_id,))


def status(order_id) -> str | None:
    row = db.fetch_one("SELECT status FROM orders WHERE id = %s", (order_id,))
    return row["status"] if row else None


def transition(cur, order: dict, owner: str, to: str, note: str, *, lease_s: int,
               retry_in_s: float | None = None) -> None:
    """Compare-and-set the status. With `retry_in_s` the order is parked: the lease is
    dropped and the recovery worker picks it up again after that delay."""
    if retry_in_s is None:
        cur.execute(
            """UPDATE orders
               SET status = %s, updated_at = now(), lease_until = now() + make_interval(secs => %s)
               WHERE id = %s AND status = %s AND lease_owner = %s
               RETURNING id""",
            (to, lease_s, order["id"], order["status"], owner),
        )
    else:
        cur.execute(
            """UPDATE orders
               SET status = %s, updated_at = now(), attempts = attempts + 1,
                   lease_owner = NULL, lease_until = NULL,
                   next_run_at = now() + make_interval(secs => %s)
               WHERE id = %s AND status = %s AND lease_owner = %s
               RETURNING id""",
            (to, retry_in_s, order["id"], order["status"], owner),
        )
    if cur.fetchone() is None:
        raise LostLease(str(order["id"]))
    if to != order["status"]:
        _log(cur, order["id"], order["status"], to, note, owner)


def try_lease(order_id, owner: str, lease_s: int) -> bool:
    """Take (or renew) the lease if the order is active, due, and not leased by a live owner."""
    row = db.fetch_one(
        """UPDATE orders SET lease_owner = %s, lease_until = now() + make_interval(secs => %s)
           WHERE id = %s AND status = ANY(%s) AND next_run_at <= now()
             AND (lease_owner IS NULL OR lease_owner = %s OR lease_until < now())
           RETURNING id""",
        (owner, lease_s, order_id, list(ACTIVE), owner),
    )
    return row is not None


def release_lease(order_id, owner: str) -> None:
    db.fetch_one(
        """UPDATE orders SET lease_owner = NULL, lease_until = NULL
           WHERE id = %s AND lease_owner = %s RETURNING id""",
        (order_id, owner),
    )


def claim_due(owner: str, lease_s: int, limit: int = 10) -> list:
    """Recovery: lease active orders whose owner died or whose retry time has come."""
    rows = db.fetch_all(
        """
        UPDATE orders SET lease_owner = %s, lease_until = now() + make_interval(secs => %s)
        WHERE id IN (
            SELECT id FROM orders
            WHERE status = ANY(%s) AND next_run_at <= now()
              AND (lease_owner IS NULL OR lease_until < now())
            ORDER BY next_run_at
            LIMIT %s
            FOR UPDATE SKIP LOCKED)
        RETURNING id
        """,
        (owner, lease_s, list(ACTIVE), limit),
    )
    return [r["id"] for r in rows]


def view(order_id) -> dict | None:
    """Everything the API shows about an order."""
    order = load(order_id)
    if order is None:
        return None
    shipments = db.fetch_all(
        "SELECT node_id, sku, qty FROM shipments WHERE order_id = %s ORDER BY node_id, sku",
        (order_id,),
    )
    by_node: dict[str, list] = {}
    for s in shipments:
        by_node.setdefault(s["node_id"], []).append({"sku": s["sku"], "qty": s["qty"]})
    return {
        "order_id": str(order["id"]),
        "status": order["status"],
        "reservation_id": str(order["reservation_id"]),
        "amount_minor": order["amount_minor"],
        "shipments": [{"node": n, "items": i} for n, i in by_node.items()],
    }


def history(order_id) -> list[dict]:
    rows = db.fetch_all(
        """SELECT from_status, to_status, note, replica, at FROM order_events
           WHERE order_id = %s ORDER BY id""",
        (order_id,),
    )
    return [{**r, "at": r["at"].isoformat()} for r in rows]


def http_status(order_status: str) -> int:
    return HTTP_STATUS.get(order_status, 202)


def _log(cur, order_id, frm, to, note, replica) -> None:
    cur.execute(
        """INSERT INTO order_events (order_id, from_status, to_status, note, replica)
           VALUES (%s, %s, %s, %s, %s)""",
        (order_id, frm, to, note, replica),
    )


def flag_if_stuck(cur, order_id, replica: str) -> bool:
    """Write a one-time "needs manual review" event if the order is stuck. Returns True
    when this call wrote it. Run by the lease owner, inside the transaction that parks."""
    cur.execute(
        f"""INSERT INTO order_events (order_id, from_status, to_status, note, replica)
            SELECT o.id, o.status, o.status,
                   %s || ': payment still unknown after ' || o.attempts || ' checks', %s
            FROM orders o
            WHERE o.id = %s AND {_STUCK}
              AND NOT EXISTS (SELECT 1 FROM order_events e
                              WHERE e.order_id = o.id AND e.note LIKE %s)
            RETURNING id""",
        (REVIEW_NOTE, replica, order_id, REVIEW_NOTE + "%"),
    )
    return cur.fetchone() is not None


def count_stuck() -> int:
    """Orders that match the stuck rule right now (the stuck_unknown_orders gauge)."""
    return db.fetch_one(f"SELECT COUNT(*)::int AS n FROM orders o WHERE {_STUCK}")["n"]
