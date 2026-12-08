"""Allocation is pure, so these tests need no database."""
import random
from itertools import combinations

from hypothesis import given, settings
from hypothesis import strategies as st

from app.allocation import (
    EVAL_BUDGET,
    MAX_CANDIDATES,
    MAX_SHIPMENTS,
    Node,
    best_plan,
    explain,
    greedy,
    merge_lines,
)


def test_one_far_node_beats_two_near_ones():
    # Worked example "fewest shipments".
    nodes = [
        Node("W1", 10, {"A": 5, "B": 5}),
        Node("S7", 5, {"C": 5}),
        Node("W2", 40, {"A": 5, "B": 5, "C": 5}),
    ]
    need = merge_lines([("A", 1), ("B", 1), ("C", 1)])

    plan = best_plan(need, nodes)
    base = greedy(need, nodes)

    assert plan.nodes == ("W2",)
    assert base.nodes == ("S7", "W1")          # greedy splits the order
    assert explain(need, nodes, plan, base)["beats_greedy"] is True


def test_safety_stock_pushes_order_elsewhere():
    # Worked example "safety stock": S7 has 3 A but keeps 2, so only 1 can ship online.
    nodes = [Node("S7", 2, {"A": 1}, held_back={"A": 2}), Node("W1", 30, {"A": 9})]
    need = {"A": 2}

    plan = best_plan(need, nodes)

    assert plan.picks == (("W1", "A", 2),)
    reasons = explain(need, nodes, plan, greedy(need, nodes))["rejected"]
    assert reasons[0]["node"] == "S7" and "safety stock" in reasons[0]["reason"]


def test_line_is_split_when_no_node_has_enough():
    nodes = [Node("W1", 10, {"A": 2}), Node("W2", 20, {"A": 2}), Node("W3", 90, {"A": 2})]
    plan = best_plan({"A": 4}, nodes)
    assert plan.nodes == ("W1", "W2")
    assert sum(q for _, _, q in plan.picks) == 4


def test_returns_none_when_stock_cannot_cover():
    assert best_plan({"A": 3}, [Node("W1", 1, {"A": 2})]) is None


def test_same_input_in_any_order_gives_same_plan():
    rng = random.Random(7)
    nodes = [Node(f"N{i}", rng.randint(1, 50), {"A": rng.randint(0, 2), "B": rng.randint(0, 2)})
             for i in range(15)]
    need = {"A": 2, "B": 2}
    first = best_plan(need, nodes)
    for _ in range(20):
        rng.shuffle(nodes)
        assert best_plan(need, nodes) == first


def test_budget_limit_still_returns_a_valid_plan():
    nodes = [Node(f"N{i:02}", i + 1, {f"S{i % 6}": 1}) for i in range(30)]
    need = {f"S{i}": 1 for i in range(6)}
    plan = best_plan(need, nodes, budget=50)
    assert plan.budget_hit
    for sku, qty in need.items():
        assert sum(q for _, s, q in plan.picks if s == sku) == qty


# --- property test: compare against brute force on small random networks --------------

def brute_force_cost(need, nodes):
    for size in range(1, len(nodes) + 1):
        costs = [sum(n.distance_km for n in combo) for combo in combinations(nodes, size)
                 if all(sum(n.can_give(s) for n in combo) >= q for s, q in need.items())]
        if costs:
            return size, min(costs)
    return None


small_node = st.builds(
    lambda i, d, a, b, c: Node(f"N{i}", d, {k: v for k, v in (("A", a), ("B", b), ("C", c)) if v}),
    st.integers(0, 999), st.integers(1, 100),
    st.integers(0, 3), st.integers(0, 3), st.integers(0, 3))


@settings(max_examples=300, deadline=None)
@given(nodes=st.lists(small_node, min_size=1, max_size=8, unique_by=lambda n: n.id),
       qa=st.integers(0, 3), qb=st.integers(0, 3), qc=st.integers(1, 3))
def test_matches_brute_force_and_never_loses_to_greedy(nodes, qa, qb, qc):
    need = {k: v for k, v in (("A", qa), ("B", qb), ("C", qc)) if v}
    plan = best_plan(need, nodes)
    optimum = brute_force_cost(need, nodes)

    if optimum is None:
        assert plan is None
        return
    if optimum[0] <= MAX_SHIPMENTS:      # beyond that we fall back to greedy by design
        assert (plan.shipments, plan.distance_km) == optimum
    base = greedy(need, nodes)
    if base is not None:
        assert plan.cost() <= base.cost()
    for sku, qty in need.items():   # every unit planned, none from a node that lacks it
        assert sum(q for _, s, q in plan.picks if s == sku) == qty
    by_id = {n.id: n for n in nodes}
    for node_id, sku, qty in plan.picks:
        assert qty <= by_id[node_id].can_give(sku)


def _assert_valid(plan, need, nodes):
    by_id = {n.id: n for n in nodes}
    for sku, qty in need.items():                            # ships exactly what was asked
        assert sum(q for _, s, q in plan.picks if s == sku) == qty
    for node_id, sku, qty in plan.picks:                     # never more than a node has
        assert 0 < qty <= by_id[node_id].can_give(sku)
    assert plan.nodes == tuple(sorted({n for n, _, _ in plan.picks}))


def test_far_node_found_among_many_more_than_24_candidates():
    # 60 nearby stores each hold one of A, B, C; only warehouse W9, farther than all of
    # them, holds all three. The search sees just 24 nodes but must still find W9.
    stores = [Node(f"S{i:02}", 1 + i, {"ABC"[i % 3]: 1}) for i in range(60)]
    nodes = stores + [Node("W9", 500, {"A": 1, "B": 1, "C": 1})]
    need = {"A": 1, "B": 1, "C": 1}
    assert len(nodes) > MAX_CANDIDATES

    plan, base = best_plan(need, nodes), greedy(need, nodes)
    _assert_valid(plan, need, nodes)
    assert plan.nodes == ("W9",) and base.shipments == 3


def test_more_than_24_candidates_still_valid_and_never_worse_than_greedy():
    rng = random.Random(24)
    for _ in range(200):
        nodes = [Node(f"N{i:03}", rng.uniform(0, 1000),
                      {sku: rng.randint(1, 3) for sku in "ABCD" if rng.random() < 0.4})
                 for i in range(rng.randint(MAX_CANDIDATES + 1, 120))]
        need = {sku: rng.randint(1, 4) for sku in rng.sample("ABCD", rng.randint(1, 4))}
        base = greedy(need, nodes)
        plan = best_plan(need, nodes)
        if base is None:                                     # stock cannot cover the order
            assert plan is None
            continue
        _assert_valid(plan, need, nodes)
        assert plan.cost() <= base.cost()
        assert plan.evaluated <= EVAL_BUDGET
