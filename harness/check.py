"""Invariant checker. Written separately from the app on purpose: a checker that reused the
app's own queries would share its bugs.

Checks, for every SKU and node:
  1. sold + reserved + available + safety = initial stock
  2. nothing sold into safety stock, nothing allocated to a node without stock
  3. reserved units equal the open holds; sold units equal confirmed shipments
  4. every confirmed order ships exactly what its hold reserved
And for money, against the payment provider's own ledger:
  5. every confirmed order was charged exactly its amount
  6. no failed/declined order was left charged; no charge exists without an order

  python check.py               # check now
  python check.py --wait 400    # first wait (up to 400 s) for holds to expire and sagas to finish
"""
import argparse
import time

import httpx

from common import PAYMENT_URL, banner, connect

PER_NODE = """
WITH s AS (
    SELECT sku, node_id, SUM(on_hand) AS initial, SUM(LEAST(safety, on_hand)) AS safety,
           SUM(GREATEST(on_hand - safety, 0)) AS sellable,
           SUM(reserved) AS reserved, SUM(sold) AS sold, SUM(available) AS available
    FROM stock GROUP BY sku, node_id),
open_holds AS (
    SELECT i.sku, i.node_id, SUM(i.qty) AS qty FROM reservation_items i
    JOIN reservations r ON r.id = i.reservation_id
    WHERE r.status IN ('HELD', 'CHECKOUT') GROUP BY i.sku, i.node_id),
shipped AS (
    SELECT sh.sku, sh.node_id, SUM(sh.qty) AS qty FROM shipments sh
    JOIN orders o ON o.id = sh.order_id
    WHERE o.status = 'CONFIRMED' GROUP BY sh.sku, sh.node_id)
SELECT s.*, COALESCE(h.qty, 0) AS held_qty, COALESCE(x.qty, 0) AS shipped_qty
FROM s LEFT JOIN open_holds h USING (sku, node_id) LEFT JOIN shipped x USING (sku, node_id)
"""

ORDER_VS_HOLD = """
SELECT o.id FROM orders o
WHERE o.status = 'CONFIRMED' AND (
    SELECT COALESCE(SUM(qty), 0) FROM shipments WHERE order_id = o.id) <> (
    SELECT COALESCE(SUM(qty), 0) FROM reservation_items WHERE reservation_id = o.reservation_id)
"""


def wait_until_quiet(conn, seconds: int) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        row = conn.execute(
            """SELECT (SELECT COALESCE(SUM(reserved), 0) FROM stock) AS reserved,
                      (SELECT COUNT(*) FROM orders WHERE status IN
                         ('PENDING', 'PAID', 'PAYMENT_UNKNOWN', 'REFUND_PENDING')) AS active""").fetchone()
        if row["reserved"] == 0 and row["active"] == 0:
            print(f"quiet: reserved = 0, active sagas = 0 "
                  f"({seconds - int(deadline - time.time())} s)")
            return
        print(f"  waiting... reserved={row['reserved']} active_sagas={row['active']}")
        time.sleep(10)
    print("gave up waiting; checking anyway")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--wait", type=int, default=0)
    args = parser.parse_args()

    results = []

    def check(name, failures):
        results.append((name, failures))

    with connect() as conn:
        if args.wait:
            wait_until_quiet(conn, args.wait)
        rows = conn.execute(PER_NODE).fetchall()
        check("sold + reserved + available + safety = initial",
              [r for r in rows if r["sold"] + r["reserved"] + r["available"] + r["safety"] != r["initial"]])
        check("no node below safety stock / no oversell",
              [r for r in rows if r["sold"] + r["reserved"] > r["sellable"]])
        check("reserved = open holds", [r for r in rows if r["reserved"] != r["held_qty"]])
        check("sold = confirmed shipments", [r for r in rows if r["sold"] != r["shipped_qty"]])
        check("each confirmed order ships exactly its hold", conn.execute(ORDER_VS_HOLD).fetchall())

        orders = conn.execute("SELECT payment_key, status, amount_minor FROM orders").fetchall()
        totals = conn.execute(
            """SELECT COUNT(*) FILTER (WHERE status = 'CONFIRMED') AS confirmed,
                      COALESCE(SUM(amount_minor) FILTER (WHERE status = 'CONFIRMED'), 0) AS revenue
               FROM orders""").fetchone()
        stock = conn.execute(
            "SELECT SUM(sold) AS sold, SUM(reserved) AS reserved FROM stock").fetchone()

    ledger = httpx.get(f"{PAYMENT_URL}/charges", timeout=10).json()
    by_key = {o["payment_key"]: o for o in orders}
    def charged_exactly(o):
        entry = ledger.get(o["payment_key"], {})
        return entry.get("status") == "charged" and entry.get("amount_minor") == o["amount_minor"]

    check("confirmed orders were charged exactly their amount",
          [o for o in orders if o["status"] == "CONFIRMED" and not charged_exactly(o)])
    check("failed orders are not left charged",
          [o for o in orders if o["status"] in ("PAYMENT_DECLINED", "PAYMENT_FAILED", "REFUNDED")
           and ledger.get(o["payment_key"], {}).get("status") == "charged"])
    check("no charge without an order",
          [k for k, v in ledger.items() if v["status"] == "charged" and k not in by_key])
    captured = sum(v["amount_minor"] for v in ledger.values() if v["status"] == "charged")

    banner("invariant check")
    for name, failures in results:
        print(f"  {'PASS' if not failures else 'FAIL'}  {name}"
              + (f"   ({len(failures)} violations, e.g. {failures[0]})" if failures else ""))
    print(f"\n  units sold {stock['sold']}, still reserved {stock['reserved']}, "
          f"confirmed orders {totals['confirmed']}")
    print(f"  revenue in orders {totals['revenue']} = captured by provider {captured}: "
          f"{'yes' if totals['revenue'] == captured else 'NO'}")
    ok = all(not f for _, f in results) and totals["revenue"] == captured
    print("\nRESULT:", "PASS" if ok else "FAIL")
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
