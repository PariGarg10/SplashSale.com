"""Shared fixtures. Database tests run against a real Postgres (TEST_DATABASE_URL), because
the hard parts here (row locks, SKIP LOCKED, CHECK constraints) only exist in a real one."""
from __future__ import annotations

import os
import threading

import pytest

from app import dashboard, db, faults
from app.checkout import Shop
from app.payments import CHARGED, DECLINED, UNKNOWN
from app.saga import SagaRunner
from app.workers import Workers

TEST_DB = os.getenv("TEST_DATABASE_URL", "postgresql://postgres@localhost:5433/splashsale_test")


class FakeGateway:
    """In-process payment provider with the same contract as the mock service.

    `script` decides what a *new* key does: 'charge', 'decline', 'timeout' (not charged)
    or 'timeout_charged' (charged, but the caller only sees a timeout). Like a real
    provider, a key that was already decided keeps its first result."""

    def __init__(self, script="charge"):
        self.script = script if callable(script) else (lambda key: script)
        self.ledger: dict[str, str] = {}
        self.amounts: dict[str, int] = {}
        self.charge_calls = 0
        self.reachable = True
        self._lock = threading.Lock()

    def charge(self, key, amount_minor, hint=None):
        with self._lock:
            self.charge_calls += 1
            if key in self.ledger:
                state = self.ledger[key]
                return CHARGED if state == "charged" else DECLINED if state in ("declined", "voided") else UNKNOWN
            outcome = self.script(key)
            self.amounts[key] = amount_minor
            if outcome == "charge":
                self.ledger[key] = "charged"
                return CHARGED
            if outcome == "decline":
                self.ledger[key] = "declined"
                return DECLINED
            if outcome == "timeout_charged":
                self.ledger[key] = "charged"
            return UNKNOWN

    def lookup(self, key):
        if not self.reachable:
            return None
        return self.ledger.get(key, "not_found")

    def void(self, key):
        if not self.reachable:
            return None
        with self._lock:
            return self.ledger.setdefault(key, "voided")

    def refund(self, key):
        if not self.reachable:
            return None
        with self._lock:
            if self.ledger.get(key) in ("charged", "refunded"):
                self.ledger[key] = "refunded"
                return "refunded"
            return None

    def captured(self) -> set[str]:
        return {k for k, v in self.ledger.items() if v == "charged"}


@pytest.fixture(scope="session")
def pool():
    db.init_pool(TEST_DB, size=60)
    yield
    db.close_pool()


@pytest.fixture
def clean(pool):
    with db.transaction() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    db.apply_schema()
    faults.arm(None)
    yield
    faults.arm(None)


@pytest.fixture
def gateway():
    return FakeGateway()


@pytest.fixture
def make_shop(clean):
    def build(gateway, replica="app1", ttl_s=300, lease_s=15):
        runner = SagaRunner(gateway, replica, lease_s)
        return Shop(runner, ttl_s)
    return build


def seed(nodes=(), skus=(), stock=()):
    """nodes: (id, kind, x, y) | skus: (id, price) | stock: (sku, node, on_hand, safety, buckets)."""
    with db.transaction() as cur:
        cur.executemany("INSERT INTO nodes VALUES (%s, %s, %s, %s)", list(nodes))
        cur.executemany("INSERT INTO skus VALUES (%s, %s, %s)",
                        [(s, s, p) for s, p in skus])
        rows = []
        for sku, node, on_hand, safety, buckets in stock:
            for b in range(buckets):
                share = on_hand // buckets + (1 if b < on_hand % buckets else 0)
                keep = safety // buckets + (1 if b < safety % buckets else 0)
                rows.append((sku, node, b, share, keep))
        cur.executemany(
            "INSERT INTO stock (sku, node_id, bucket, on_hand, safety) VALUES (%s, %s, %s, %s, %s)",
            rows)


def stock_of(sku, node) -> dict:
    return db.fetch_one(
        """SELECT SUM(available)::int AS available, SUM(reserved)::int AS reserved,
                  SUM(sold)::int AS sold
           FROM stock WHERE sku = %s AND node_id = %s""", (sku, node))


def expire_all_holds():
    db.fetch_all("UPDATE reservations SET expires_at = now() - interval '1 second' "
                 "WHERE status = 'HELD' RETURNING id")


def expire_all_leases():
    db.fetch_all("UPDATE orders SET lease_until = now() - interval '1 second', "
                 "next_run_at = now() - interval '1 second' "
                 "WHERE lease_owner IS NOT NULL OR status = 'PAYMENT_UNKNOWN' RETURNING id")
    db.fetch_all("UPDATE idempotency_keys SET lease_until = now() - interval '1 second' "
                 "WHERE state = 'IN_PROGRESS' RETURNING key")


def recover_everything(gateway, replica="app2", rounds=10):
    """Act like a surviving replica: run the recovery worker until nothing is left."""
    workers = Workers(SagaRunner(gateway, replica, 15), 1, 1)
    for _ in range(rounds):
        expire_all_leases()
        if workers.recover_once() == 0:
            break
    workers.reap_once()


def assert_invariants():
    report = dashboard.invariants()
    broken = [c for c in report["checks"] if c["violations"]]
    assert not broken, broken


def order_count() -> int:
    return db.fetch_one("SELECT COUNT(*)::int AS n FROM orders")["n"]
