"""Shared settings and small helpers for the harness scripts."""
import json
import os
import statistics
import time
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row

API_URL = os.getenv("API_URL", "http://localhost:8080")
PAYMENT_URL = os.getenv("PAYMENT_URL", "http://localhost:9000")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://splashsale:splashsale@localhost:5433/splashsale")
OUT = Path(__file__).parent / "out"
SCHEMA = Path(__file__).parent.parent / "app" / "schema.sql"


def connect(wait_s: float = 60):
    """Connect, retrying while Postgres is still starting up (e.g. first run on a slow disk)."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            return psycopg.connect(DATABASE_URL, autocommit=True, row_factory=dict_row)
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                raise
            print("waiting for the database...")
            time.sleep(2)


def client(base=API_URL, timeout=30.0) -> httpx.Client:
    limits = httpx.Limits(max_connections=400, max_keepalive_connections=400)
    return httpx.Client(base_url=base, timeout=timeout, limits=limits)


def percentile(values, p):
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    return statistics.quantiles(values, n=100, method="inclusive")[p - 1]


def write_jsonl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


def read_jsonl(path: Path | str):
    with Path(path).open() as f:
        return [json.loads(line) for line in f if line.strip()]


def save_result(name: str, ok: bool, **data) -> None:
    """Machine-readable result for report.py: out/<name>.json."""
    OUT.mkdir(parents=True, exist_ok=True)
    payload = {"name": name, "ok": ok, "at": time.strftime("%Y-%m-%d %H:%M:%S"), **data}
    (OUT / f"{name}.json").write_text(json.dumps(payload, indent=2, default=str))


def banner(title):
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")
