"""Load the flash-sale network and stock.

  * 5 warehouses and 200 stores on a 1000 x 1000 km map
  * 50 scarce SKUs with about 1,200 units that online orders may take in total
  * SKU-01..SKU-05 are the "hot" ones: their warehouse stock is split into 8 buckets
  * a tiny fixed set of EX-* SKUs and nodes that reproduce the worked examples

Deterministic: the same --seed always gives the same data.

You can also bring your own data as three CSV files in one folder (see data/sample/):
  nodes.csv   id,kind,x_km,y_km                    kind is warehouse or store
  skus.csv    id,name,price_minor                   price in cents
  stock.csv   sku,node_id,on_hand,safety,buckets    buckets > 1 marks a hot SKU

  python generate.py --if-empty                 # used by docker compose: seed once
  python generate.py --reset --seed 999         # wipe everything, new random data
  python generate.py --reset --from data/sample # wipe everything, load your CSVs
  python generate.py --export data/mine         # write the --seed data as CSVs to edit
"""
import argparse
import csv
import random
from pathlib import Path

import httpx
from common import PAYMENT_URL, connect

from app.db import ensure_schema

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


def read_csvs(folder: str):
    """Read nodes.csv, skus.csv and stock.csv. Stops with a clear message on bad data."""
    def rows(name):
        path = Path(folder) / name
        if not path.exists():
            raise SystemExit(f"missing {path}")
        with path.open(newline="", encoding="utf-8-sig") as f:
            return [{k.strip(): (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]

    def number(row, field, cast, where, minimum=0, maximum=None):
        try:
            value = cast(row[field])
        except (KeyError, ValueError):
            raise SystemExit(f"{where}: '{field}' must be a number, got {row.get(field)!r}") from None
        if value < minimum:
            raise SystemExit(f"{where}: '{field}' must be at least {minimum}, got {value}")
        if maximum is not None and value > maximum:
            raise SystemExit(f"{where}: '{field}' must be at most {maximum}, got {value}")
        return value

    nodes, skus, stock = [], [], []
    for i, r in enumerate(rows("nodes.csv"), start=2):
        where = f"nodes.csv line {i}"
        if r.get("kind") not in ("warehouse", "store"):
            raise SystemExit(f"{where}: kind must be warehouse or store, got {r.get('kind')!r}")
        # the API accepts ship-to points within +-10,000 km, so nodes must be on that map too
        nodes.append((r["id"], r["kind"], number(r, "x_km", float, where, -10_000, 10_000),
                      number(r, "y_km", float, where, -10_000, 10_000)))
    for i, r in enumerate(rows("skus.csv"), start=2):
        skus.append((r["id"], r.get("name") or r["id"], number(r, "price_minor", int, f"skus.csv line {i}")))

    for name, ids in (("nodes.csv", [n[0] for n in nodes]), ("skus.csv", [k[0] for k in skus])):
        if any(not i for i in ids):
            raise SystemExit(f"{name}: every row needs an id")
        if len(ids) != len(set(ids)):
            raise SystemExit(f"{name}: ids must be unique")
        if any(i.startswith("EX-") for i in ids):
            raise SystemExit(f"{name}: ids starting with EX- are kept for the worked examples")
    node_ids, sku_ids = {n[0] for n in nodes}, {s[0] for s in skus}
    for i, r in enumerate(rows("stock.csv"), start=2):
        where = f"stock.csv line {i}"
        if r.get("sku") not in sku_ids:
            raise SystemExit(f"{where}: sku {r.get('sku')!r} is not in skus.csv")
        if r.get("node_id") not in node_ids:
            raise SystemExit(f"{where}: node {r.get('node_id')!r} is not in nodes.csv")
        buckets = number(r, "buckets", int, where, 1) if r.get("buckets") else 1
        stock.append((r["sku"], r["node_id"], number(r, "on_hand", int, where),
                      number(r, "safety", int, where) if r.get("safety") else 0, buckets))
    if not stock:
        raise SystemExit("stock.csv has no rows")
    if len({(r[0], r[1]) for r in stock}) != len(stock):
        raise SystemExit("stock.csv: each (sku, node_id) pair may appear only once")
    return nodes, skus, stock


def write_csvs(folder: str, nodes, skus, stock):
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    for name, header, data in (("nodes.csv", ["id", "kind", "x_km", "y_km"], nodes),
                               ("skus.csv", ["id", "name", "price_minor"], skus),
                               ("stock.csv", ["sku", "node_id", "on_hand", "safety", "buckets"], stock)):
        with (out / name).open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(data)
    print(f"wrote {len(nodes)} nodes, {len(skus)} SKUs, {len(stock)} stock rows to {out}/")


def bucket_rows(sku, node, on_hand, safety, buckets):
    for b in range(buckets):
        share = on_hand // buckets + (1 if b < on_hand % buckets else 0)
        keep = safety // buckets + (1 if b < safety % buckets else 0)
        yield (sku, node, b, share, keep)


def load(conn, data):
    nodes, skus, stock = (list(part) for part in data)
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
        "SELECT SUM(available)::int AS n FROM stock WHERE sku NOT LIKE 'EX-%%'").fetchone()["n"]
    print(f"seeded {len(nodes)} nodes, {len(skus)} SKUs; {total} units sellable online "
          f"across the {len(skus) - len(EXAMPLE_SKUS)} sale SKUs")


def reset(conn):
    conn.execute("TRUNCATE shipments, order_events, orders, reservation_items, reservations, "
                 "idempotency_keys, stock, skus, nodes")
    try:
        httpx.delete(f"{PAYMENT_URL}/charges", timeout=5)
    except httpx.HTTPError:
        print("note: could not reset the mock payment provider")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, default=2027, help="random data from this seed")
    parser.add_argument("--from", dest="source", metavar="DIR", help="load your own CSVs instead")
    parser.add_argument("--export", metavar="DIR", help="write the data as CSVs and stop")
    parser.add_argument("--if-empty", action="store_true", help="do nothing if data exists")
    parser.add_argument("--reset", action="store_true", help="wipe everything first")
    args = parser.parse_args()

    data = read_csvs(args.source) if args.source else build(args.seed)
    if args.export:
        write_csvs(args.export, *data)
        return

    with connect() as conn:
        with conn.transaction(), conn.cursor() as cur:
            ensure_schema(cur)      # skipped if the replicas already applied it
        has_data = conn.execute("SELECT EXISTS (SELECT 1 FROM nodes) AS x").fetchone()["x"]
        if has_data and args.if_empty:
            print("data already present; leaving it alone")
            return
        if has_data or args.reset:
            reset(conn)
        load(conn, data)


if __name__ == "__main__":
    main()
