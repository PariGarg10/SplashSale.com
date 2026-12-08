"""Allocation benchmark: our search vs the greedy baseline on a fixed test set.

Two sets of orders, all planned against the seeded flash-sale network:
  * realistic: random 2-4 line carts shipped to random places
  * traps: carts built so that nearby stores each hold part of the order while one
    farther warehouse holds all of it (the pattern that makes greedy split)

Prints the split-shipment rate (orders needing more than one shipment) for both
planners, plus how long our search takes.

  python alloc_bench.py --orders 1000
"""
import argparse
import math
import random
import time

from common import banner, percentile, save_result
from generate import build

from app.allocation import Node, best_plan, greedy


def network(seed: int):
    nodes, _, stock = build(seed)
    where = {n[0]: (n[2], n[3]) for n in nodes}
    avail: dict[str, dict[str, int]] = {}
    for sku, node, on_hand, safety, _ in stock:
        if on_hand - safety > 0:
            avail.setdefault(node, {})[sku] = on_hand - safety
    return where, avail


def nodes_for(where, avail, ship_to):
    return [Node(n, round(math.hypot(x - ship_to[0], y - ship_to[1]), 1), avail.get(n, {}))
            for n, (x, y) in where.items() if n in avail]


def realistic_orders(rng, avail, count):
    skus = sorted({s for stock in avail.values() for s in stock})
    for _ in range(count):
        yield ({s: 1 for s in rng.sample(skus, rng.randint(2, 4))},
               (rng.uniform(0, 1000), rng.uniform(0, 1000)))


def trap_orders(rng, where, avail, count):
    """Pick a warehouse, order 2-3 SKUs it fully holds, ship to a spot near stores that
    each hold one of them."""
    warehouses = [w for w in avail if w.startswith("W")]
    made = 0
    while made < count:
        w = rng.choice(warehouses)
        skus = [s for s, q in avail[w].items() if q >= 1]
        pick = rng.sample(skus, min(len(skus), rng.randint(2, 3)))
        stores = [n for n in avail if n.startswith("S") and any(s in avail[n] for s in pick)]
        if not stores:
            continue
        anchor = where[rng.choice(stores)]
        yield {s: 1 for s in pick}, (anchor[0] + rng.uniform(-20, 20), anchor[1] + rng.uniform(-20, 20))
        made += 1


def evaluate(name, orders, where, avail):
    stats = {"orders": 0, "greedy_split": 0, "ours_split": 0, "greedy_ships": 0,
             "ours_ships": 0, "greedy_km": 0.0, "ours_km": 0.0, "budget_hits": 0, "better": 0}
    times = []
    for need, ship_to in orders:
        nodes = nodes_for(where, avail, ship_to)
        base = greedy(need, nodes)
        t0 = time.perf_counter()
        plan = best_plan(need, nodes)
        times.append(time.perf_counter() - t0)
        if plan is None or base is None:
            continue
        stats["orders"] += 1
        stats["greedy_split"] += base.shipments > 1
        stats["ours_split"] += plan.shipments > 1
        stats["greedy_ships"] += base.shipments
        stats["ours_ships"] += plan.shipments
        stats["greedy_km"] += base.distance_km
        stats["ours_km"] += plan.distance_km
        stats["budget_hits"] += plan.budget_hit
        stats["better"] += plan.cost() < base.cost()
        assert plan.cost() <= base.cost(), "search must never lose to greedy"

    stats["p95_ms"] = round(percentile(times, 95) * 1000, 2)
    n = stats["orders"]
    print(f"\n{name}: {n} orders")
    print(f"  {'':22}{'greedy':>12}{'ours':>12}")
    print(f"  {'split-shipment rate':22}{stats['greedy_split'] / n:>11.1%} {stats['ours_split'] / n:>11.1%}")
    print(f"  {'shipments per order':22}{stats['greedy_ships'] / n:>12.2f}{stats['ours_ships'] / n:>12.2f}")
    print(f"  {'distance per order km':22}{stats['greedy_km'] / n:>12.0f}{stats['ours_km'] / n:>12.0f}")
    print(f"  orders improved: {stats['better']}   budget hits: {stats['budget_hits']}   "
          f"plan time p50 {percentile(times, 50) * 1000:.2f} ms, p95 {percentile(times, 95) * 1000:.2f} ms")
    return stats


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--orders", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=2027)
    args = parser.parse_args()

    where, avail = network(args.seed)
    rng = random.Random(1)
    banner("allocation benchmark (lower is better)")
    real = evaluate("realistic carts", realistic_orders(rng, avail, args.orders), where, avail)
    trap = evaluate("trap carts", trap_orders(rng, where, avail, args.orders // 2), where, avail)
    ok = all(s["ours_split"] < s["greedy_split"] for s in (real, trap))
    print("\nRESULT:", "PASS (strictly below greedy)" if ok else "CHECK")
    save_result("alloc", ok, realistic=real, trap=trap)
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
