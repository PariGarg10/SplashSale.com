"""Row-level stock operations. Every function takes an open cursor; the caller owns the
transaction.

There is no global lock. Each statement touches only the (sku, node, bucket) rows it
needs, and the `no_oversell` CHECK on the stock table rejects any write that would sell
more than exists. To avoid deadlocks, every caller touches rows in the same order:
sorted by (sku, node_id, bucket).
"""
from __future__ import annotations

from psycopg import errors


class Shortage(Exception):
    """A node no longer has the units the plan expected: another buyer got there first.
    The caller re-reads stock and plans again."""

    def __init__(self, sku: str, node_id: str):
        super().__init__(f"{sku} ran out at {node_id}")
        self.sku, self.node_id = sku, node_id


def row_key(item: dict) -> tuple:
    return (item["sku"], item["node_id"], item["bucket"])


def snapshot(cur, skus) -> list[dict]:
    """Per (node, sku): units online orders may take, and units held back as safety stock.
    A plain read (no locks): it is only a starting point for planning."""
    cur.execute(
        """
        SELECT s.node_id, n.x_km, n.y_km, s.sku,
               SUM(s.available)::int                 AS available,
               SUM(LEAST(s.safety, s.on_hand))::int  AS held_back
        FROM stock s
        JOIN nodes n ON n.id = s.node_id
        WHERE s.sku = ANY(%s)
        GROUP BY s.node_id, n.x_km, n.y_km, s.sku
        """,
        (list(skus),),
    )
    return cur.fetchall()


def hold(cur, sku: str, node_id: str, qty: int) -> list[tuple[int, int]]:
    """Move `qty` units of one SKU at one node from available to reserved.
    Returns [(bucket, qty), ...]. Raises Shortage if the node can no longer cover it.

    The WHERE clauses below already stop overselling. If the `no_oversell` CHECK fires
    anyway (a bug, or someone lowering on_hand at the same moment), we still treat it as
    "this node ran out": the caller re-plans or answers 409, never 500. The savepoint is
    what lets the transaction carry on after the failed statement."""
    try:
        with cur.connection.transaction():
            return _hold(cur, sku, node_id, qty)
    except errors.CheckViolation:
        raise Shortage(sku, node_id) from None


def _hold(cur, sku: str, node_id: str, qty: int) -> list[tuple[int, int]]:
    # 1. One bucket with enough stock that nobody is writing right now (no waiting).
    bucket = _attempt(cur, _SKIP_BUSY, {"sku": sku, "node": node_id, "qty": qty})
    if bucket is not None:
        return [(bucket, qty)]

    # 2. All such buckets are busy: wait for ONE of them, not for all of them. Waiting on a
    #    single row is what stops buyers queueing behind each other on a hot SKU.
    for _ in range(3):
        cur.execute(_PICK, {"sku": sku, "node": node_id, "qty": qty})
        pick = cur.fetchone()
        if pick is None:
            break
        bucket = _attempt(cur, _WAIT_FOR_ONE, {"sku": sku, "node": node_id, "qty": qty,
                                               "bucket": pick["bucket"]})
        if bucket is not None:
            return [(bucket, qty)]

    # 3. No single bucket has enough: lock all buckets of this pair (in bucket order, so
    #    two buyers cannot deadlock) and take from several.
    cur.execute(
        """
        SELECT bucket, available FROM stock
        WHERE sku = %s AND node_id = %s
        ORDER BY bucket
        FOR NO KEY UPDATE
        """,
        (sku, node_id),
    )
    rows = cur.fetchall()
    if sum(r["available"] for r in rows) < qty:
        raise Shortage(sku, node_id)

    taken, left = [], qty
    for r in rows:
        take = min(left, r["available"])
        if take <= 0:
            continue
        cur.execute(
            "UPDATE stock SET reserved = reserved + %s WHERE sku = %s AND node_id = %s AND bucket = %s",
            (take, sku, node_id, r["bucket"]),
        )
        taken.append((r["bucket"], take))
        left -= take
        if not left:
            break
    return taken


_SKIP_BUSY = """
    UPDATE stock SET reserved = reserved + %(qty)s
    WHERE (sku, node_id, bucket) = (
        SELECT sku, node_id, bucket FROM stock
        WHERE sku = %(sku)s AND node_id = %(node)s AND available >= %(qty)s
        ORDER BY random()
        LIMIT 1
        FOR NO KEY UPDATE SKIP LOCKED)
    RETURNING bucket
"""

_PICK = """
    SELECT bucket FROM stock
    WHERE sku = %(sku)s AND node_id = %(node)s AND available >= %(qty)s
    ORDER BY random()
    LIMIT 1
"""

_WAIT_FOR_ONE = """
    UPDATE stock SET reserved = reserved + %(qty)s
    WHERE sku = %(sku)s AND node_id = %(node)s AND bucket = %(bucket)s AND available >= %(qty)s
    RETURNING bucket
"""


class _NothingTaken(Exception):
    pass


def _attempt(cur, sql: str, params: dict) -> int | None:
    """Run one UPDATE ... RETURNING bucket inside a savepoint.

    Postgres keeps a row lock even when the locked row then fails the `available` check.
    A stray lock like that can deadlock with other buyers, so when nothing was taken we
    roll the savepoint back, which releases it."""
    try:
        with cur.connection.transaction():
            cur.execute(sql, params)
            row = cur.fetchone()
            if row is None:
                raise _NothingTaken
            return row["bucket"]
    except _NothingTaken:
        return None


def release(cur, items: list[dict]) -> None:
    """Give held units back: reserved -> available."""
    cur.executemany(
        """UPDATE stock SET reserved = reserved - %(qty)s
           WHERE sku = %(sku)s AND node_id = %(node_id)s AND bucket = %(bucket)s""",
        sorted(items, key=row_key),
    )


def sell(cur, items: list[dict]) -> None:
    """Turn held units into sold units: reserved -> sold."""
    cur.executemany(
        """UPDATE stock SET reserved = reserved - %(qty)s, sold = sold + %(qty)s
           WHERE sku = %(sku)s AND node_id = %(node_id)s AND bucket = %(bucket)s""",
        sorted(items, key=row_key),
    )
