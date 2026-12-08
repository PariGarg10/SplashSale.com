"""Background loops that run inside every replica.

  * reaper    - releases expired holds, so stock comes back without any API call
  * recovery  - resumes orders whose driver died, and retries parked payment checks
  * heartbeat - records that this replica is alive (shown on the dashboard)
  * cleanup   - deletes finished idempotency keys older than the retention window (24 h)

Every replica runs all of them. SKIP LOCKED and leases make that safe, and it means there is
no single "scheduler" replica whose death would stop recovery.
"""
from __future__ import annotations

import logging
import threading

from . import db, metrics, orders, reservations
from .saga import SagaRunner, new_owner

log = logging.getLogger(__name__)
CLEANUP_BATCH = 1000


class Workers:
    def __init__(self, runner: SagaRunner, reaper_every_s: float, recovery_every_s: float,
                 key_retention_h: float = 24):
        self.runner = runner
        self.key_retention_h = key_retention_h
        self._stop = threading.Event()
        self._loops = [
            ("reaper", reaper_every_s, self.reap_once),
            ("recovery", recovery_every_s, self.recover_once),
            ("heartbeat", 1.0, self.heartbeat_once),
            ("cleanup", 60.0, self.cleanup_once),
        ]
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        for name, every, fn in self._loops:
            t = threading.Thread(target=self._loop, args=(name, every, fn), daemon=True, name=name)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=5)

    def reap_once(self) -> int:
        released = 0
        while True:   # drain in batches so one huge backlog cannot block a transaction
            n = db.run_in_tx(reservations.expire_due)
            released += n
            if n < 200:
                break
        if released:
            metrics.EXPIRED.inc(released)
            log.info("released %d expired holds", released)
        return released

    def recover_once(self) -> int:
        owner = new_owner(self.runner.replica_id)
        due = orders.claim_due(owner, self.runner.lease_s)
        for order_id in due:
            self.runner.run(order_id, owner)
            metrics.RECOVERED.inc()
        metrics.STUCK_UNKNOWN.set(orders.count_stuck())
        return len(due)

    def cleanup_once(self) -> int:
        """Delete DONE keys past the retention window, in small batches. IN_PROGRESS keys are
        never touched: a request may still be running, or a crashed one may be taken over."""
        deleted = 0
        while True:
            rows = db.fetch_all(
                """DELETE FROM idempotency_keys
                   WHERE (scope, key) IN (
                       SELECT scope, key FROM idempotency_keys
                       WHERE state = 'DONE'
                         AND created_at < now() - make_interval(secs => %s)
                       ORDER BY created_at
                       LIMIT %s
                       FOR UPDATE SKIP LOCKED)
                   RETURNING key""",
                (self.key_retention_h * 3600, CLEANUP_BATCH))
            deleted += len(rows)
            if len(rows) < CLEANUP_BATCH:
                break
        if deleted:
            metrics.KEYS_DELETED.inc(deleted)
            log.info("deleted %d idempotency keys older than %g h", deleted, self.key_retention_h)
        return deleted

    def heartbeat_once(self) -> None:
        db.fetch_one(
            """INSERT INTO replicas (id) VALUES (%s)
               ON CONFLICT (id) DO UPDATE SET last_seen = now()
               RETURNING id""",
            (self.runner.replica_id,),
        )

    def _loop(self, name, every, fn) -> None:
        while not self._stop.wait(every):
            try:
                fn()
            except Exception:  # noqa: BLE001 - a worker must never die; log and go again
                log.exception("%s tick failed", name)
