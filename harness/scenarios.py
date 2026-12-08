"""Run the worked examples from the problem statement against the live stack.

Each scenario prints PASS/FAIL and one line of evidence. The EX-* SKUs and nodes exist only
for this script; before each scenario their stock is topped up to the starting level the
example describes (history is kept, so the invariant checker still balances).

  python scenarios.py
"""
import os
import threading
import time
import uuid

from common import API_URL, banner, client, connect, save_result

APP1_URL = os.getenv("APP1_URL", "http://localhost:8001")
APP2_URL = os.getenv("APP2_URL", "http://localhost:8002")
HOME = {"x_km": 0, "y_km": 0}
results = []
evidence = []


def restock(conn, sku, node, available):
    """Top up so that `available` units can ship online (safety stock is unchanged)."""
    conn.execute(
        """UPDATE stock SET on_hand = %s + LEAST(safety, on_hand) + reserved + sold
           WHERE sku = %s AND node_id = %s""", (available, sku, node))


def level(conn, sku, node):
    return conn.execute("SELECT available, reserved, sold FROM stock WHERE sku = %s AND node_id = %s",
                        (sku, node)).fetchone()


def checkout(http, lines, outcome="charge", key=None):
    body = {"lines": [{"sku": s, "qty": q} for s, q in lines], "ship_to": HOME,
            "payment_outcome": outcome}
    r = http.post("/checkout", json=body, headers={"Idempotency-Key": key or str(uuid.uuid4())})
    return r.status_code, r.json()


def scenario(fn):
    def run(conn, http):
        name = fn.__name__.replace("_", " ")
        try:
            ok, evidence_text = fn(conn, http)
        except Exception as exc:  # noqa: BLE001 - report and keep going
            ok, evidence_text = False, f"error: {exc!r}"
        results.append(ok)
        evidence.append({"scenario": name, "ok": ok, "evidence": evidence_text})
        print(f"  {'PASS' if ok else 'FAIL'}  {name:22} {evidence_text}")
    return run


@scenario
def hold_and_expiry(conn, http):
    restock(conn, "EX-A", "EX-W1", 10)
    r = http.post("/reservations", json={"lines": [{"sku": "EX-A", "qty": 3}], "ship_to": HOME},
                  headers={"Idempotency-Key": str(uuid.uuid4())}).json()
    held = level(conn, "EX-A", "EX-W1")
    # Fast-forward the clock for this hold only, then let the reaper do its job.
    conn.execute("UPDATE reservations SET expires_at = now() WHERE id = %s", (r["reservation_id"],))
    for _ in range(50):
        time.sleep(0.2)
        after = level(conn, "EX-A", "EX-W1")
        if after["reserved"] == 0:
            break
    ok = (held["available"], held["reserved"]) == (7, 3) and \
         (after["available"], after["reserved"]) == (10, 0)
    return ok, (f"held: {held['available']} available / {held['reserved']} reserved -> "
                f"after expiry: {after['available']} / {after['reserved']} (no API call)")


@scenario
def last_unit_race(conn, _):
    restock(conn, "EX-LAST", "EX-W1", 1)
    codes = []

    def buy(url):
        with client(url) as http:
            codes.append(checkout(http, [("EX-LAST", 1)])[0])

    threads = [threading.Thread(target=buy, args=(u,)) for u in (APP1_URL, APP2_URL)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    sold = level(conn, "EX-LAST", "EX-W1")
    return sorted(codes) == [201, 409], f"app1 + app2 at once -> {sorted(codes)}, unit left: {sold['available']}"


@scenario
def payment_declined(conn, http):
    restock(conn, "EX-B", "EX-W1", 10)
    before = level(conn, "EX-B", "EX-W1")
    code, body = checkout(http, [("EX-B", 2)], "decline")
    after = level(conn, "EX-B", "EX-W1")
    return (code, body["status"]) == (402, "PAYMENT_DECLINED") and before == after, \
        f"{code} {body['status']}, stock {before['available']} -> {after['available']}"


@scenario
def payment_unknown(conn, http):
    restock(conn, "EX-B", "EX-W1", 10)
    code, body = checkout(http, [("EX-B", 1)], "timeout")
    held = level(conn, "EX-B", "EX-W1")["reserved"]
    final = body["status"]
    for _ in range(60):
        final = http.get(f"/orders/{body['order_id']}").json()["status"]
        if final in ("CONFIRMED", "PAYMENT_FAILED"):
            break
        time.sleep(0.5)
    after = level(conn, "EX-B", "EX-W1")["reserved"]
    ok = code == 202 and body["status"] == "PAYMENT_UNKNOWN" and held == 1 and after == 0
    return ok, f"{code} PAYMENT_UNKNOWN, 1 unit still held -> reconciled to {final}"


@scenario
def fewest_shipments(conn, http):
    for sku, node in [("EX-A", "EX-W1"), ("EX-B", "EX-W1"), ("EX-C", "EX-S7"),
                      ("EX-A", "EX-W2"), ("EX-B", "EX-W2"), ("EX-C", "EX-W2")]:
        restock(conn, sku, node, 10)
    code, body = checkout(http, [("EX-A", 1), ("EX-B", 1), ("EX-C", 1)])
    why = http.get(f"/orders/{body['order_id']}/explain").json()
    nodes = [s["node"] for s in body["shipments"]]
    return code == 201 and nodes == ["EX-W2"] and why["greedy"]["nodes"] == ["EX-S7", "EX-W1"], \
        f"shipped from {nodes}; greedy would use {why['greedy']['nodes']}"


@scenario
def safety_stock(conn, http):
    restock(conn, "EX-SAFE", "EX-S7", 1)
    restock(conn, "EX-SAFE", "EX-W1", 5)
    code, body = checkout(http, [("EX-SAFE", 2)])
    why = http.get(f"/orders/{body['order_id']}/explain").json()
    s7 = next(r for r in why["rejected"] if r["node"] == "EX-S7")
    nodes = [s["node"] for s in body["shipments"]]
    return code == 201 and nodes == ["EX-W1"] and "safety stock" in s7["reason"], \
        f"shipped from {nodes}; EX-S7: {s7['reason']}"


@scenario
def idempotent_replay(conn, http):
    restock(conn, "EX-A", "EX-W1", 10)
    key, answers = f"k-77-{uuid.uuid4().hex[:6]}", []

    def send():
        with client() as h:
            answers.append(checkout(h, [("EX-A", 1)], key=key))

    threads = [threading.Thread(target=send) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    answers.append(checkout(http, [("EX-A", 1)], key=key))
    orders = conn.execute("SELECT COUNT(*) AS n FROM orders WHERE idempotency_key = %s",
                          (key,)).fetchone()["n"]
    same = len({(c, b["order_id"]) for c, b in answers}) == 1
    return same and orders == 1, f"3 sends with one key -> 1 order, identical answers: {same}"


def main():
    banner(f"worked examples against {API_URL}")
    with connect() as conn, client() as http:
        if not http.get("/api/dashboard").json().get("payment_hints"):
            raise SystemExit("The payment examples need demo mode (off by default).\n"
                             "Run harness/demo_mode.sh first (or: make scenarios).")
        for run in (hold_and_expiry, last_unit_race, payment_declined, payment_unknown,
                    fewest_shipments, safety_stock, idempotent_replay):
            run(conn, http)
    print(f"\n{sum(results)}/{len(results)} passed. The crash scenario runs in crash_demo.sh "
          "(it needs to restart a container).")
    save_result("scenarios", all(results), scenarios=evidence)
    raise SystemExit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
