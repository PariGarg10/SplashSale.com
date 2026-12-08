"""Connection pool and a small transaction helper.

Connections run in autocommit mode, so the only transactions are the explicit
`transaction()` blocks below. That makes every transaction boundary visible in the code.
"""
import hashlib
import random
import time
from contextlib import contextmanager
from pathlib import Path

from psycopg import errors
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

_pool: ConnectionPool | None = None

# Errors where simply running the same transaction again is the right fix.
TRANSIENT = (errors.DeadlockDetected, errors.SerializationFailure)


def init_pool(url: str, size: int = 20) -> ConnectionPool:
    global _pool
    close_pool()
    _pool = ConnectionPool(
        url,
        min_size=2,
        max_size=size,
        kwargs={"autocommit": True, "row_factory": dict_row},
        open=True,
    )
    _pool.wait(timeout=30)
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def pool() -> ConnectionPool:
    if _pool is None:
        raise RuntimeError("database pool is not initialised")
    return _pool


@contextmanager
def transaction():
    """Yield a cursor inside one transaction. Commits on success, rolls back on any error."""
    with pool().connection() as conn, conn.transaction(), conn.cursor() as cur:
        yield cur


def run_in_tx(fn, *, retry_on: tuple = (), attempts: int = 4):
    """Run fn(cursor) in a fresh transaction, retrying on transient errors.

    `retry_on` adds extra exception types worth a retry (for example a stock race that a
    fresh read will resolve). The last failure is re-raised unchanged.
    """
    retryable = TRANSIENT + tuple(retry_on)
    for attempt in range(attempts):
        try:
            with transaction() as cur:
                return fn(cur)
        except retryable:
            if attempt == attempts - 1:
                raise
            time.sleep(0.005 * (2 ** attempt) + random.random() * 0.01)


def fetch_one(sql: str, params=None) -> dict | None:
    with pool().connection() as conn:
        return conn.execute(sql, params).fetchone()


def fetch_all(sql: str, params=None) -> list[dict]:
    with pool().connection() as conn:
        return conn.execute(sql, params).fetchall()


SCHEMA_SQL = Path(__file__).parent / "schema.sql"


def apply_schema() -> None:
    with transaction() as cur:
        ensure_schema(cur)


def ensure_schema(cur) -> bool:
    """Create the tables, but only if this exact schema.sql was never applied.

    Re-running it would be harmless but not free: even CREATE INDEX IF NOT EXISTS locks its
    table against writes first, so a replica restarting under load could stall checkouts
    or deadlock with them. So we store a fingerprint of the file and skip it next time.
    The advisory lock stops two replicas (or the seed job) racing on start-up.
    Returns True if the schema was applied now."""
    sql = SCHEMA_SQL.read_text()
    digest = hashlib.sha256(sql.encode()).hexdigest()[:16]
    cur.execute("SELECT pg_advisory_xact_lock(42)")
    cur.execute("CREATE TABLE IF NOT EXISTS schema_version "
                "(digest TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
    cur.execute("SELECT 1 FROM schema_version WHERE digest = %s", (digest,))
    if cur.fetchone():
        return False
    cur.execute(sql)
    cur.execute("INSERT INTO schema_version (digest) VALUES (%s)", (digest,))
    return True
