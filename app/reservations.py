"""Cart holds: specific units at specific nodes, kept for a few minutes.

Life of a reservation:
    HELD ──checkout──▶ CHECKOUT ──payment ok──▶ COMMITTED   (units become sold)
      │                    └──payment failed──▶ RELEASED    (units go back)
      └──time runs out──▶ EXPIRED                           (units go back, no API call)

Every status change is a guarded UPDATE (`WHERE status = ...`), so stock is released or
sold exactly once even if two replicas try at the same moment.
"""
from __future__ import annotations

import math
import uuid

from psycopg.types.json import Jsonb

from . import allocation, inventory
from .errors import InvalidRequest, NotFound, OutOfStock, ReservationExpired, ReservationUnavailable

OPEN = ("HELD", "CHECKOUT")


def create(cur, *, key: str, lines: list[tuple[str, int]], ship_to: tuple[float, float],
           ttl_s: int, status: str = "HELD") -> dict:
    """Plan the order and hold its units. Returns the existing reservation if `key` was
    already used. Raises OutOfStock, or inventory.Shortage when we lose a race (the caller
    retries with a fresh read)."""
    existing = get_by_key(cur, key)
    if existing:
        return existing

    need = allocation.merge_lines(lines)
    _check_skus(cur, need)
    nodes = candidate_nodes(cur, need, ship_to)

    plan = allocation.best_plan(need, nodes)
    if plan is None:
        raise OutOfStock(f"not enough stock for {_short_sku(need, nodes)}",
                         sku=_short_sku(need, nodes))
    explanation = allocation.explain(need, nodes, plan, allocation.greedy(need, nodes))

    reservation_id = uuid.uuid4()
    cur.execute(
        """
        INSERT INTO reservations (id, idempotency_key, status, lines, ship_x_km, ship_y_km,
                                  plan, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))
        """,
        (reservation_id, key, status, Jsonb([{"sku": s, "qty": q} for s, q in need.items()]),
         ship_to[0], ship_to[1], Jsonb(explanation), ttl_s),
    )

    # Stock rows are written last, so their row locks are held for the shortest time.
    items = []
    for node_id, sku, qty in sorted(plan.picks, key=lambda p: (p[1], p[0])):
        for bucket, taken in inventory.hold(cur, sku, node_id, qty):
            items.append({"reservation_id": reservation_id, "sku": sku, "node_id": node_id,
                          "bucket": bucket, "qty": taken})
    cur.executemany(
        """INSERT INTO reservation_items (reservation_id, sku, node_id, bucket, qty)
           VALUES (%(reservation_id)s, %(sku)s, %(node_id)s, %(bucket)s, %(qty)s)""",
        items,
    )
    return get(cur, reservation_id)


def get(cur, reservation_id) -> dict | None:
    cur.execute("SELECT * FROM reservations WHERE id = %s", (reservation_id,))
    return cur.fetchone()


def get_by_key(cur, key: str) -> dict | None:
    cur.execute("SELECT * FROM reservations WHERE idempotency_key = %s", (key,))
    return cur.fetchone()


def items(cur, reservation_id) -> list[dict]:
    cur.execute(
        "SELECT sku, node_id, bucket, qty FROM reservation_items WHERE reservation_id = %s",
        (reservation_id,),
    )
    return cur.fetchall()


def start_checkout(cur, reservation_id) -> dict:
    """HELD -> CHECKOUT. From here the reaper leaves it alone; the saga owns it."""
    cur.execute(
        """UPDATE reservations SET status = 'CHECKOUT'
           WHERE id = %s AND status = 'HELD' AND expires_at > now()
           RETURNING *""",
        (reservation_id,),
    )
    row = cur.fetchone()
    if row:
        return row

    current = get(cur, reservation_id)
    if current is None:
        raise NotFound("reservation not found", reservation_id=str(reservation_id))
    if current["status"] in ("HELD", "EXPIRED"):
        raise ReservationExpired("reservation has expired", reservation_id=str(reservation_id))
    raise ReservationUnavailable(f"reservation is already {current['status']}",
                                 reservation_id=str(reservation_id))


def release(cur, reservation_id, final_status: str = "RELEASED") -> bool:
    """Close an open reservation and give its units back. False if it was already closed."""
    cur.execute(
        """UPDATE reservations SET status = %s, closed_at = now()
           WHERE id = %s AND status = ANY(%s)
           RETURNING id""",
        (final_status, reservation_id, list(OPEN)),
    )
    if cur.fetchone() is None:
        return False
    inventory.release(cur, items(cur, reservation_id))
    return True


def commit(cur, reservation_id) -> list[dict]:
    """CHECKOUT -> COMMITTED: held units become sold. Returns the items."""
    cur.execute(
        """UPDATE reservations SET status = 'COMMITTED', closed_at = now()
           WHERE id = %s AND status = 'CHECKOUT'
           RETURNING id""",
        (reservation_id,),
    )
    if cur.fetchone() is None:
        raise RuntimeError(f"reservation {reservation_id} is not in CHECKOUT")
    sold = items(cur, reservation_id)
    inventory.sell(cur, sold)
    return sold


def expire_due(cur, limit: int = 200) -> int:
    """Release holds whose time is up. Safe on every replica at once: SKIP LOCKED makes
    each replica take a different batch, and a hold being checked out right now is locked
    by that checkout, so it is skipped too."""
    cur.execute(
        """
        UPDATE reservations SET status = 'EXPIRED', closed_at = now()
        WHERE id IN (
            SELECT id FROM reservations
            WHERE status = 'HELD' AND expires_at <= now()
            ORDER BY expires_at
            LIMIT %s
            FOR UPDATE SKIP LOCKED)
        RETURNING id
        """,
        (limit,),
    )
    expired = [r["id"] for r in cur.fetchall()]
    if expired:
        cur.execute(
            "SELECT sku, node_id, bucket, qty FROM reservation_items WHERE reservation_id = ANY(%s)",
            (expired,),
        )
        inventory.release(cur, cur.fetchall())
    return len(expired)


def to_json(row: dict, with_plan: bool = False) -> dict:
    body = {
        "reservation_id": str(row["id"]),
        "status": row["status"],
        "lines": row["lines"],
        "expires_at": row["expires_at"].isoformat(),
        "shipments": row["plan"]["shipments"],
        "nodes": [c["node"] for c in row["plan"]["chosen"]],
    }
    if with_plan:
        body["allocation"] = row["plan"]
    return body


# --- helpers -------------------------------------------------------------------------

def _check_skus(cur, need: dict[str, int]) -> None:
    cur.execute("SELECT id FROM skus WHERE id = ANY(%s)", (list(need),))
    known = {r["id"] for r in cur.fetchall()}
    unknown = sorted(set(need) - known)
    if unknown:
        raise InvalidRequest("unknown sku", skus=unknown)


def candidate_nodes(cur, need, ship_to) -> list[allocation.Node]:
    nodes: dict[str, dict] = {}
    for r in inventory.snapshot(cur, need):
        node = nodes.setdefault(r["node_id"], {
            "distance_km": round(math.hypot(r["x_km"] - ship_to[0], r["y_km"] - ship_to[1]), 1),
            "available": {}, "held_back": {},
        })
        if r["available"] > 0:
            node["available"][r["sku"]] = r["available"]
        if r["held_back"] > 0:
            node["held_back"][r["sku"]] = r["held_back"]
    return [allocation.Node(id=i, **v) for i, v in sorted(nodes.items())]


def _short_sku(need, nodes) -> str:
    for sku, qty in need.items():
        if sum(n.can_give(sku) for n in nodes) < qty:
            return sku
    return next(iter(need))
