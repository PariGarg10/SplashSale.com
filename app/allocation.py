"""Choose which fulfilment nodes ship an order.

Priority, in this order:
  1. fewest shipments (distinct nodes),
  2. then shortest total distance (sum of each used node's distance to the customer),
  3. then node ids, so the same input always gives the same answer.

"Nearest node per line" (greedy) splits orders that one farther node could ship whole.
Picking nodes is a small set-cover problem, so we try node sets of size 1, 2, 3, ... and
stop at the first size that can cover the order. Two limits keep the cost predictable:
  * only the MAX_CANDIDATES most useful nodes take part in the search,
  * at most EVAL_BUDGET node sets are checked; past that we keep the best plan found.
The result is compared with greedy at the end, so it is never worse than the baseline.

This module is pure (no database, no I/O), which keeps it easy to test and benchmark.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from itertools import combinations

MAX_CANDIDATES = 24
MAX_SHIPMENTS = 4
EVAL_BUDGET = 20_000


@dataclass(frozen=True)
class Node:
    id: str
    distance_km: float
    available: dict[str, int]                                # units online orders may take
    held_back: dict[str, int] = field(default_factory=dict)  # units kept as safety stock

    def can_give(self, sku: str) -> int:
        return self.available.get(sku, 0)


@dataclass(frozen=True)
class Plan:
    picks: tuple[tuple[str, str, int], ...]   # (node_id, sku, qty)
    nodes: tuple[str, ...]                    # nodes used, sorted by id
    distance_km: float
    evaluated: int = 0
    budget_hit: bool = False

    @property
    def shipments(self) -> int:
        return len(self.nodes)

    def cost(self) -> tuple:
        return (self.shipments, round(self.distance_km, 6), self.nodes)


def merge_lines(lines) -> dict[str, int]:
    """[(sku, qty), ...] -> {sku: total_qty}, so a SKU listed twice is planned once."""
    need: dict[str, int] = {}
    for sku, qty in lines:
        need[sku] = need.get(sku, 0) + qty
    return dict(sorted(need.items()))


def greedy(need: dict[str, int], nodes: list[Node]) -> Plan | None:
    """The baseline: each line goes to the nearest node that has all of it, else is split."""
    by_distance = sorted(nodes, key=lambda n: (n.distance_km, n.id))
    picks = []
    for sku, qty in need.items():
        whole = next((n for n in by_distance if n.can_give(sku) >= qty), None)
        if whole:
            picks.append((whole.id, sku, qty))
            continue
        left = qty
        for node in by_distance:
            take = min(left, node.can_give(sku))
            if take:
                picks.append((node.id, sku, take))
                left -= take
            if not left:
                break
        if left:
            return None
    return _make_plan(picks, nodes)


def best_plan(need: dict[str, int], nodes: list[Node],
              max_shipments: int = MAX_SHIPMENTS, budget: int = EVAL_BUDGET) -> Plan | None:
    """Fewest shipments, then shortest distance. None if the stock cannot cover the order."""
    useful = [n for n in nodes if any(n.can_give(sku) for sku in need)]
    if not _covers(useful, need):
        return None

    baseline = greedy(need, useful)
    candidates = _shortlist(need, useful, baseline)

    chosen, evaluated, budget_hit = None, 0, False
    for size in range(1, min(max_shipments, len(candidates)) + 1):
        best_key = None
        for combo in combinations(candidates, size):
            evaluated += 1
            if evaluated > budget:
                budget_hit = True
                break
            if not _covers(combo, need):
                continue
            key = (sum(n.distance_km for n in combo), tuple(sorted(n.id for n in combo)))
            if best_key is None or key < best_key:
                best_key, chosen = key, combo
        if chosen or budget_hit:
            break

    plan = _assign(need, chosen, nodes) if chosen else None
    if plan is None or (baseline is not None and baseline.cost() < plan.cost()):
        plan = baseline
    return replace(plan, evaluated=evaluated, budget_hit=budget_hit)


def explain(need: dict[str, int], nodes: list[Node], plan: Plan,
            baseline: Plan | None, max_rejected: int = 8) -> dict:
    """A human-readable answer to "why these nodes?", stored with the reservation."""
    by_id = {n.id: n for n in nodes}
    chosen = []
    for node_id in sorted(plan.nodes, key=lambda i: (by_id[i].distance_km, i)):
        chosen.append({
            "node": node_id,
            "distance_km": by_id[node_id].distance_km,
            "ships": [{"sku": s, "qty": q} for n, s, q in plan.picks if n == node_id],
        })

    rejected = []
    for node in sorted(nodes, key=lambda n: (n.distance_km, n.id)):
        if node.id in plan.nodes or not _relevant(node, need):
            continue
        rejected.append({"node": node.id, "distance_km": node.distance_km,
                         "reason": _why_not(node, need, plan)})
        if len(rejected) == max_rejected:
            break

    return {
        "rule": "fewest shipments, then shortest total distance",
        "shipments": plan.shipments,
        "distance_km": round(plan.distance_km, 1),
        "chosen": chosen,
        "rejected": rejected,
        "greedy": None if baseline is None else {
            "nodes": list(baseline.nodes),
            "shipments": baseline.shipments,
            "distance_km": round(baseline.distance_km, 1),
        },
        "beats_greedy": baseline is not None and plan.cost() < baseline.cost(),
        "search": {"evaluated": plan.evaluated, "budget": EVAL_BUDGET,
                   "budget_hit": plan.budget_hit},
    }


# --- helpers -------------------------------------------------------------------------

def _covers(nodes, need: dict[str, int]) -> bool:
    return all(sum(n.can_give(sku) for n in nodes) >= qty for sku, qty in need.items())


def _shortlist(need, nodes, baseline: Plan | None) -> list[Node]:
    """Keep the nodes most likely to be in the best plan: those covering the most units
    first, then the nearest. Greedy's own nodes always stay in, so the search can at least
    rebuild the baseline."""
    def usefulness(n: Node):
        covered = sum(min(n.can_give(sku), qty) for sku, qty in need.items())
        return (-covered, n.distance_km, n.id)

    keep = {n.id for n in sorted(nodes, key=usefulness)[:MAX_CANDIDATES]}
    if baseline is not None:
        keep.update(baseline.nodes)
    return sorted((n for n in nodes if n.id in keep), key=lambda n: (n.distance_km, n.id))


def _assign(need, combo, all_nodes) -> Plan:
    """Split each line across the chosen nodes, nearest first."""
    ordered = sorted(combo, key=lambda n: (n.distance_km, n.id))
    picks = []
    for sku, qty in need.items():
        left = qty
        for node in ordered:
            take = min(left, node.can_give(sku))
            if take:
                picks.append((node.id, sku, take))
                left -= take
            if not left:
                break
    return _make_plan(picks, all_nodes)


def _make_plan(picks, nodes) -> Plan:
    distance = {n.id: n.distance_km for n in nodes}
    used = tuple(sorted({node_id for node_id, _, _ in picks}))
    return Plan(picks=tuple(sorted(picks, key=lambda p: (p[1], p[0]))), nodes=used,
                distance_km=sum(distance[n] for n in used))


def _relevant(node: Node, need) -> bool:
    return any(node.can_give(s) or node.held_back.get(s, 0) for s in need)


def _why_not(node: Node, need: dict[str, int], plan: Plan) -> str:
    for sku, qty in need.items():
        free, kept = node.can_give(sku), node.held_back.get(sku, 0)
        if free < qty <= free + kept:
            return (f"safety stock: has {free + kept} x {sku} but {kept} are kept for "
                    f"in-store shoppers, so only {free} can ship online")

    if all(node.can_give(sku) >= qty for sku, qty in need.items()):
        extra = node.distance_km - plan.distance_km
        return f"could ship everything, but is {extra:.1f} km farther than the chosen plan"

    missing = [sku for sku, qty in need.items() if node.can_give(sku) < qty]
    if plan.shipments == 1:
        return f"missing {', '.join(missing)}: using it would add a second shipment"
    return f"not part of the cheapest {plan.shipments}-shipment combination"
