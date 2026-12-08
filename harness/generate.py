"""Load the flash-sale network and stock.

  * 5 warehouses and 200 stores on a 1000 x 1000 km map
  * 50 scarce SKUs with about 1,200 units that online orders may take in total
  * SKU-01..SKU-05 are the "hot" ones: their warehouse stock is split into 8 buckets
  * a tiny fixed set of EX-* SKUs and nodes that reproduce the worked examples

Deterministic: the same --seed always gives the same data.

  python generate.py --if-empty     # used by docker compose: seed once
  python generate.py --reset        # wipe orders/holds/stock and seed again
"""
import argparse
import random

import httpx

from common import PAYMENT_URL, SCHEMA, connect

ITEMS = ["Linen shirt", "Denim jacket", "Silk scarf", "Wool coat", "Chelsea boots",
         "Pleated skirt", "Cargo trousers", "Knit cardigan", "Leather belt", "Canvas tote"]
COLOURS = ["black", "ivory", "olive", "navy", "rust"]
HOT_SKUS = 5
HOT_BUCKETS = 8

# Worked examples (distances are from the origin, where the scenarios ship to).
EXAMPLE_NODES = [("EX-W1", "warehouse", 10, 0), ("EX-S7", "store", 5, 0),
                 ("EX-W2", "warehouse", 0, 40)]
EXAMPLE_SKUS = [("EX-A", "Example A", 2000), ("EX-B", "Example B", 1500),
                ("EX-C", "Example C", 1000), ("EX-SAFE", "Example safety", 900),
                ("EX-LAST", "Example last unit", 5000)]
EXAMPLE_STOCK = [  # sku, node, on_hand, safety
    ("EX-A", "EX-W1", 10, 0), ("EX-B", "EX-W1", 10, 0), ("EX-C", "EX-S7", 10, 0),
    ("EX-A", "EX-W2", 10, 0), ("EX-B", "EX-W2", 10, 0), ("EX-C", "EX-W2", 10, 0),
    ("EX-SAFE", "EX-S7", 3, 2), ("EX-SAFE", "EX-W1", 5, 0),
    ("EX-LAST", "EX-W1", 1, 0),
]


def build(seed: int):
    rng = random.Random(seed)
    nodes = [(f"W{i}", "warehouse", x, y) for i, (x, y) in
             enumerate([(150, 200), (820, 180), (500, 520), (200, 830), (790, 800)], start=1)]
    nodes += [(f"S{i:03}", "store", round(rng.uniform(0, 1000), 1), round(rng.uniform(0, 1000), 1))
              for i in range(1, 201)]

    skus, stock = [], []
    for i in range(1, 51):
        sku = f"SKU-{i:02}"
        skus.append((sku, f"{ITEMS[i % 10]}, {COLOURS[i % 5]}", rng.randrange(1999, 14999, 500)))
        hot = i <= HOT_SKUS
        for w in rng.sample(range(1, 6), 3 if hot else 2):
            stock.append((sku, f"W{w}", rng.randint(9, 12) if hot else rng.randint(5, 8), 0,
                          HOT_BUCKETS if hot else 1))
        for s in rng.sample(range(1, 201), 6):
            stock.append((sku, f"S{s:03}", rng.randint(1, 4), 1, 1))
    return nodes, skus, stock


def bucket_rows(sku, node, on_hand, safety, buckets):
    for b in range(buckets):
        share = on_hand // buckets + (1 if b < on_hand % buckets else 0)
        keep = safety // buckets + (1 if b < safety % buckets else 0)
        yield (sku, node, b, share, keep)


def load(conn, seed: int):
    nodes, skus, stock = build(seed)
    nodes += EXAMPLE_NODES
    skus += EXAMPLE_SKUS
    stock += [(s, n, on_hand, safety, 1) for s, n, on_hand, safety in EXAMPLE_STOCK]
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany("INSERT INTO nodes VALUES (%s, %s, %s, %s)", nodes)
        cur.executemany("INSERT INTO skus VALUES (%s, %s, %s)", skus)
        cur.executemany(
            "INSERT INTO stock (sku, node_id, bucket, on_hand, safety) VALUES (%s, %s, %s, %s, %s)",
            [row for s in stock for row in bucket_rows(*s)])
    total = conn.execute(
        "SELECT SUM(available)::int AS n FROM stock WHERE sku LIKE 'SKU-%%'").fetchone()["n"]
    print(f"seeded {len(nodes)} nodes, {len(skus)} SKUs; {total} units sellable online "
          f"across the 50 flash-sale SKUs")


def reset(conn):
    conn.execute("TRUNCATE shipments, order_events, orders, reservation_items, reservations, "
                 "idempotency_keys, stock, skus, nodes")
    try:
        httpx.delete(f"{PAYMENT_URL}/charges", timeout=5)
    except httpx.HTTPError:
        print("note: could not reset the mock payment provider")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, default=2027)
    parser.add_argument("--if-empty", action="store_true", help="do nothing if data exists")
    parser.add_argument("--reset", action="store_true", help="wipe everything first")
    args = parser.parse_args()

    with connect() as conn:
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(42)")
            conn.execute(SCHEMA.read_text())
        has_data = conn.execute("SELECT EXISTS (SELECT 1 FROM nodes) AS x").fetchone()["x"]
        if has_data and args.if_empty:
            print("data already present; leaving it alone")
            return
        if has_data or args.reset:
            reset(conn)
        load(conn, args.seed)


if __name__ == "__main__":
    main()
