"""Replay random idempotency keys from the last load run and prove nothing changes.

For each sampled request, send the exact same body with the same key. The response must
be identical (status code and body), and the number of orders must not grow.

  python replay.py --sample 500
"""
import argparse
import random

from common import OUT, banner, client, connect, read_jsonl, save_result
from load import send


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", type=int, default=500)
    parser.add_argument("--seed", type=int, default=11)
    args = parser.parse_args()

    done = [r for r in read_jsonl(OUT / "results.jsonl") if r["status"] != 0]
    sample = random.Random(args.seed).sample(done, min(args.sample, len(done)))

    with connect() as conn:
        def counts():
            return conn.execute("SELECT (SELECT COUNT(*) FROM orders) AS orders, "
                                "(SELECT COUNT(*) FROM reservations) AS holds").fetchone()
        before = counts()
        http = client()
        mismatches = []
        for r in sample:
            status, body, _, _ = send(http, r["path"], r["key"], r["body"])
            if (status, body) != (r["status"], r["response"]):
                mismatches.append((r["key"], r["status"], status))
        after = counts()

    banner(f"replay: {len(sample)} idempotency keys")
    print(f"identical responses : {len(sample) - len(mismatches)}/{len(sample)}")
    print(f"orders before/after : {before['orders']} -> {after['orders']}")
    print(f"holds  before/after : {before['holds']} -> {after['holds']}")
    for key, old, new in mismatches[:10]:
        print(f"  MISMATCH {key}: {old} -> {new}")
    ok = not mismatches and before == after
    print("RESULT:", "PASS" if ok else "FAIL")
    save_result("replay", ok, sampled=len(sample), identical=len(sample) - len(mismatches),
                orders_before=before["orders"], orders_after=after["orders"],
                holds_before=before["holds"], holds_after=after["holds"])
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
