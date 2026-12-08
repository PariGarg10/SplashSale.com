"""Read-only queries for the dashboard and the built-in invariant self-check."""
from __future__ import annotations

from . import db, orders

INVARIANT_SQL = """
WITH s AS (
    SELECT sku, node_id,
           SUM(on_hand) AS on_hand, SUM(LEAST(safety, on_hand)) AS safety,
           SUM(reserved) AS reserved, SUM(sold) AS sold, SUM(available) AS available
    FROM stock GROUP BY sku, node_id
), held AS (
    SELECT i.sku, i.node_id, SUM(i.qty) AS qty
    FROM reservation_items i JOIN reservations r ON r.id = i.reservation_id
    WHERE r.status IN ('HELD', 'CHECKOUT')
    GROUP BY i.sku, i.node_id
), shipped AS (
    SELECT sh.sku, sh.node_id, SUM(sh.qty) AS qty
    FROM shipments sh JOIN orders o ON o.id = sh.order_id
    WHERE o.status = 'CONFIRMED'
    GROUP BY sh.sku, sh.node_id
)
SELECT
    COUNT(*) FILTER (WHERE s.sold + s.reserved + s.available + s.safety <> s.on_hand) AS balance,
    COUNT(*) FILTER (WHERE s.available < 0)                                         AS below_safety,
    COUNT(*) FILTER (WHERE s.reserved <> COALESCE(held.qty, 0))                     AS reserved_drift,
    COUNT(*) FILTER (WHERE s.sold <> COALESCE(shipped.qty, 0))                      AS sold_drift
FROM s
LEFT JOIN held    USING (sku, node_id)
LEFT JOIN shipped USING (sku, node_id)
"""

CHECKS = [
    ("balance", "sold + reserved + available + safety = initial, for every SKU and node"),
    ("below_safety", "no node sells into its safety stock"),
    ("reserved_drift", "reserved units match the open holds"),
    ("sold_drift", "sold units match confirmed shipments"),
    ("stale_holds", "no hold outlives its expiry by more than 10 seconds"),
]


def invariants() -> dict:
    counts = db.fetch_one(INVARIANT_SQL)
    counts["stale_holds"] = db.fetch_one(
        """SELECT COUNT(*) AS n FROM reservations
           WHERE status = 'HELD' AND expires_at < now() - interval '10 seconds'""")["n"]
    checks = [{"name": name, "rule": rule, "violations": int(counts[name] or 0)}
              for name, rule in CHECKS]
    return {"ok": all(c["violations"] == 0 for c in checks), "checks": checks}


def recovery() -> dict:
    """Evidence of failover: orders finished by a different replica than the one that
    started them, holds released by the reaper, and payments that had to be reconciled."""
    counts = db.fetch_one(
        """SELECT
             (SELECT COUNT(*) FROM (
                SELECT order_id FROM order_events GROUP BY order_id
                HAVING COUNT(DISTINCT split_part(replica, '/', 1)) > 1) x)::int AS rescued,
             (SELECT COUNT(*) FROM reservations WHERE status = 'EXPIRED')::int AS expired,
             (SELECT COUNT(DISTINCT order_id) FROM order_events
              WHERE from_status = 'PAYMENT_UNKNOWN' AND to_status <> 'PAYMENT_UNKNOWN')::int
                AS reconciled""")
    # One row per rescued order: its latest step, done by a replica that did not start it.
    recent = db.fetch_all(
        """WITH started AS (
             SELECT DISTINCT ON (order_id) order_id, split_part(replica, '/', 1) AS started_on
             FROM order_events ORDER BY order_id, id),
           taken AS (
             SELECT DISTINCT ON (e.order_id) e.id, e.order_id, e.from_status, e.to_status, e.at,
                    split_part(e.replica, '/', 1) AS by_replica, s.started_on
             FROM order_events e JOIN started s USING (order_id)
             WHERE split_part(e.replica, '/', 1) <> s.started_on
               AND e.from_status IS DISTINCT FROM e.to_status   -- skip review flags
             ORDER BY e.order_id, e.id DESC)
           SELECT order_id, from_status, to_status, at, by_replica, started_on
           FROM taken ORDER BY id DESC LIMIT 4""")
    counts["stuck"] = orders.count_stuck()
    return {**counts, "recent": [{**r, "order_id": str(r["order_id"]), "at": r["at"].isoformat()}
                                 for r in recent]}


def summary() -> dict:
    totals = db.fetch_one(
        """SELECT COALESCE(SUM(on_hand), 0)::int AS on_hand,
                  COALESCE(SUM(available), 0)::int AS available,
                  COALESCE(SUM(reserved), 0)::int AS reserved,
                  COALESCE(SUM(sold), 0)::int AS sold,
                  COALESCE(SUM(LEAST(safety, on_hand)), 0)::int AS safety
           FROM stock""")
    by_sku = db.fetch_all(
        """SELECT s.sku, k.name, k.price_minor,
                  SUM(s.available)::int AS available, SUM(s.reserved)::int AS reserved,
                  SUM(s.sold)::int AS sold, COUNT(DISTINCT s.node_id)::int AS nodes,
                  MAX(s.bucket)::int + 1 AS buckets
           FROM stock s JOIN skus k ON k.id = s.sku
           GROUP BY s.sku, k.name, k.price_minor
           ORDER BY s.sku LIKE 'EX-%%', s.sku""")
    statuses = db.fetch_all("SELECT status, COUNT(*)::int AS n FROM orders GROUP BY status")
    recent = db.fetch_all(
        """SELECT o.id, o.status, o.amount_minor, o.created_at,
                  r.plan -> 'shipments' AS shipments,
                  (SELECT split_part(e.replica, '/', 1) FROM order_events e
                   WHERE e.order_id = o.id ORDER BY e.id DESC LIMIT 1) AS last_replica
           FROM orders o JOIN reservations r ON r.id = o.reservation_id
           ORDER BY o.created_at DESC LIMIT 12""")
    holds = db.fetch_one(
        "SELECT COUNT(*)::int AS n FROM reservations WHERE status = 'HELD'")["n"]
    replicas = db.fetch_all(
        """SELECT id, last_seen > now() - interval '5 seconds' AS alive,
                  EXTRACT(EPOCH FROM now() - last_seen)::int AS seconds_ago
           FROM replicas ORDER BY id""")
    return {
        "totals": {**totals, "open_holds": holds},
        "skus": by_sku,
        "orders": {r["status"]: r["n"] for r in statuses},
        "recent": [{**r, "id": str(r["id"]), "created_at": r["created_at"].isoformat()}
                   for r in recent],
        "replicas": replicas,
        "invariants": invariants(),
        "recovery": recovery(),
    }
