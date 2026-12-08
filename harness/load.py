"""Flash-sale load: many concurrent checkouts across every sale SKU, through the load balancer.

It reads the SKUs and the map from the database, so it works on any data generate.py
loaded (random or your own CSVs). Hot SKUs (split into buckets) get 8x the demand.

Behaves like a careful client: if a request fails in transit (a replica was killed, the
connection dropped, 502/503/504), it retries with the SAME idempotency key. Some carts are
abandoned (reserved, never paid) so the expiry reaper has work to do.

Every final response is written to out/results.jsonl for replay.py and the report.

  python load.py --checkouts 5000 --concurrency 150
"""
import argparse
import random
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import httpx
from common import OUT, banner, client, connect, percentile, save_result, write_jsonl

RETRYABLE = {500, 502, 503, 504}


def catalogue():
    """Sale SKUs (hot ones weighted 8x, like a real flash sale) and the map's corners."""
    with connect() as conn:
        rows = conn.execute("""
            SELECT sku, MAX(bucket) > 0 AS hot FROM stock
            WHERE sku NOT LIKE 'EX-%%' GROUP BY sku ORDER BY sku""").fetchall()
        box = conn.execute("""
            SELECT MIN(x_km) AS x0, MAX(x_km) AS x1, MIN(y_km) AS y0, MAX(y_km) AS y1
            FROM nodes WHERE id NOT LIKE 'EX-%%'""").fetchone()
    if not rows:
        raise SystemExit("no stock loaded: run generate.py first")
    return ([r["sku"] for r in rows], [8 if r["hot"] else 1 for r in rows],
            (box["x0"], box["x1"], box["y0"], box["y1"]))


def make_cart(rng: random.Random, skus: list[str], weights: list[int]) -> list[dict]:
    picked = set(rng.choices(skus, weights, k=rng.choice([1, 1, 2, 3])))
    return [{"sku": s, "qty": rng.choice([1, 1, 1, 2])} for s in sorted(picked)]


def send(http: httpx.Client, path: str, key: str, body: dict, attempts: int = 8):
    """POST with retries on transport failures. Returns (status, json, tries, served_by)."""
    for attempt in range(1, attempts + 1):
        try:
            r = http.post(path, json=body, headers={"Idempotency-Key": key})
            still_running = r.status_code == 409 and r.json().get("error") == "REQUEST_IN_PROGRESS"
            if r.status_code not in RETRYABLE and not still_running:
                return r.status_code, r.json(), attempt, r.headers.get("x-served-by", "?")
        except (httpx.HTTPError, ValueError):   # dropped connection or a non-JSON error page
            pass
        time.sleep(min(2.0, 0.1 * 2 ** attempt) + random.random() * 0.1)
    return 0, {"error": "GAVE_UP"}, attempts, "-"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkouts", type=int, default=5000)
    parser.add_argument("--concurrency", type=int, default=150)
    parser.add_argument("--abandon", type=float, default=0.05, help="share of carts never paid")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    skus, weights, (x0, x1, y0, y1) = catalogue()
    rng = random.Random(args.seed)
    jobs = []
    for _ in range(args.checkouts):
        abandoned = rng.random() < args.abandon
        body = {"lines": make_cart(rng, skus, weights),
                "ship_to": {"x_km": round(rng.uniform(x0, x1)), "y_km": round(rng.uniform(y0, y1))}}
        jobs.append(("/reservations" if abandoned else "/checkout", f"load-{uuid.uuid4()}", body))

    results, latencies, lock = [], [], threading.Lock()
    http = client()

    def run(job):
        path, key, body = job
        started = time.perf_counter()
        status, resp, tries, served_by = send(http, path, key, body)
        elapsed = time.perf_counter() - started
        with lock:
            latencies.append(elapsed)
            results.append({"path": path, "key": key, "body": body, "status": status,
                            "response": resp, "tries": tries, "served_by": served_by})

    banner(f"load: {args.checkouts} requests over {len(skus)} SKUs "
           f"({weights.count(8)} hot), concurrency {args.concurrency}")
    t0 = time.perf_counter()
    with ThreadPoolExecutor(args.concurrency) as pool:
        list(pool.map(run, jobs))
    took = time.perf_counter() - t0
    write_jsonl(OUT / "results.jsonl", results)

    outcome = Counter(
        f"{r['status']} {r['response'].get('status') or r['response'].get('error')}" for r in results)
    print(f"finished in {took:.1f}s  ({len(results) / took:.0f} req/s)")
    print(f"latency p50 {percentile(latencies, 50) * 1000:.0f} ms, "
          f"p95 {percentile(latencies, 95) * 1000:.0f} ms")
    print(f"retried in transit: {sum(1 for r in results if r['tries'] > 1)}   "
          f"gave up: {sum(1 for r in results if r['status'] == 0)}")
    print("served by:", dict(Counter(r["served_by"] for r in results)))
    print("\noutcomes:")
    for name, n in outcome.most_common():
        print(f"  {n:6}  {name}")
    print(f"\nresults written to {OUT / 'results.jsonl'}")
    save_result("load", True, requests=len(results), seconds=round(took, 1),
                rps=round(len(results) / took), p50_ms=round(percentile(latencies, 50) * 1000),
                p95_ms=round(percentile(latencies, 95) * 1000),
                retried=sum(1 for r in results if r["tries"] > 1),
                gave_up=sum(1 for r in results if r["status"] == 0),
                served_by=dict(Counter(r["served_by"] for r in results)),
                outcomes=dict(outcome.most_common()))


if __name__ == "__main__":
    main()
