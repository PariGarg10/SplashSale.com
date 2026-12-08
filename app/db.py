"""Connection pool and a small transaction helper.

Connections run in autocommit mode, so the only transactions are the explicit
`transaction()` blocks below. That makes every transaction boundary visible in the code.
"""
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


def apply_schema() -> None:
    """Create tables if missing. An advisory lock stops two replicas racing on start-up."""
    sql = (Path(__file__).parent / "schema.sql").read_text()
    with transaction() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(42)")
        cur.execute(sql)
