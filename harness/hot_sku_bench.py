"""Hot-SKU benchmark: how much do stock buckets help when everyone wants the same item?

Runs the real reservation code (planning + row-level holds) against a scratch database,
with many buyers all reserving one SKU at one warehouse. Compares 1 bucket (every buyer
waits on the same row lock) with N buckets (buyers spread over N rows).

Buyers run in several processes so that Python itself is not the bottleneck: we want to
measure the database row lock, which is what buckets are meant to relieve.

A row lock is held until COMMIT finishes, so the gain depends on how long a commit takes.
On a laptop SSD a commit is ~0.1 ms and the lock barely matters; on cloud disks it is a few
milliseconds. --commit-ms adds that delay (Postgres `commit_delay`) to model a cloud disk;
--commit-ms 0 measures the raw local machine.

  python hot_sku_bench.py --procs 8 --threads 8 --seconds 10 --buckets 8 --commit-ms 3
"""
import argparse
import multiprocessing as mp
import threading
import time
import uuid

import psycopg
from common import DATABASE_URL, SCHEMA, banner, percentile, save_result

from app import db, reservations

BENCH_DB = "splashsale_bench"


def bench_url() -> str:
    base, _, _ = DATABASE_URL.rpartition("/")
    return f"{base}/{BENCH_DB}"


def prepare(buckets: int, commit_ms: float) -> None:
    with psycopg.connect(DATABASE_URL, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {BENCH_DB} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {BENCH_DB}")
        admin.execute(f"ALTER DATABASE {BENCH_DB} SET commit_delay = {int(commit_ms * 1000)}")
        admin.execute(f"ALTER DATABASE {BENCH_DB} SET commit_siblings = 1")
    with psycopg.connect(bench_url(), autocommit=True) as conn:
        conn.execute(SCHEMA.read_text())
        conn.execute("INSERT INTO nodes VALUES ('W1', 'warehouse', 0, 0)")
        conn.execute("INSERT INTO skus VALUES ('HOT', 'Hot item', 1000)")
        per_bucket = 1_000_000 // buckets
        for b in range(buckets):
            conn.execute("INSERT INTO stock (sku, node_id, bucket, on_hand) VALUES ('HOT', 'W1', %s, %s)",
                         (b, per_bucket))


def run_process(threads: int, seconds: float, out) -> None:
    db.init_pool(bench_url(), size=threads + 2)
    stop = time.perf_counter() + seconds
    latencies, lock = [], threading.Lock()

    def buyer():
        mine = []
        while time.perf_counter() < stop:
            t0 = time.perf_counter()
            db.run_in_tx(lambda cur: reservations.create(
                cur, key=str(uuid.uuid4()), lines=[("HOT", 1)], ship_to=(0, 0), ttl_s=300))
            mine.append(time.perf_counter() - t0)
        with lock:
            latencies.extend(mine)

    workers = [threading.Thread(target=buyer) for _ in range(threads)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    db.close_pool()
    out.put(latencies)


def run(procs: int, threads: int, seconds: float) -> list[float]:
    out = mp.Queue()
    workers = [mp.Process(target=run_process, args=(threads, seconds, out)) for _ in range(procs)]
    for w in workers:
        w.start()
    latencies = [x for _ in workers for x in out.get()]
    for w in workers:
        w.join()
    return latencies


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--procs", type=int, default=8)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--buckets", type=int, default=8)
    parser.add_argument("--commit-ms", type=float, default=3.0)
    args = parser.parse_args()

    buyers = args.procs * args.threads
    banner(f"hot-SKU benchmark: {buyers} buyers on one SKU, {args.seconds:.0f} s per setting, "
           f"commit latency +{args.commit_ms} ms")
    rows = []
    for buckets in (1, args.buckets):
        prepare(buckets, args.commit_ms)
        lat = run(args.procs, args.threads, args.seconds)
        rows.append((buckets, len(lat) / args.seconds, percentile(lat, 50), percentile(lat, 95)))

    print(f"  {'buckets':>8} {'holds/s':>10} {'p50 ms':>9} {'p95 ms':>9}")
    for buckets, rate, p50, p95 in rows:
        print(f"  {buckets:>8} {rate:>10.0f} {p50 * 1000:>9.1f} {p95 * 1000:>9.1f}")
    gain = rows[1][1] / rows[0][1]
    print(f"\n  throughput gain with {args.buckets} buckets: {gain:.2f}x")
    save_result("hot", gain > 1.5, buyers=buyers, commit_ms=args.commit_ms, gain=round(gain, 2),
                rows=[{"buckets": b, "holds_per_s": round(r), "p50_ms": round(p50 * 1000, 1),
                       "p95_ms": round(p95 * 1000, 1)} for b, r, p50, p95 in rows])
    with psycopg.connect(DATABASE_URL, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {BENCH_DB} WITH (FORCE)")


if __name__ == "__main__":
    main()
