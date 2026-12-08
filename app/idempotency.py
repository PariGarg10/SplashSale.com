"""Idempotency keys for every write endpoint.

The first request with a key claims it (IN_PROGRESS) and runs the handler; its response is
stored (DONE). A retry with the same key:
  * gets the stored response if the first call finished,
  * waits for it if the first call is still running,
  * takes over if the first call's replica died (its claim lease ran out).
While the handler runs, its claim is renewed every few seconds, so a slow but alive request
is never taken over; only a dead one (no more renewals) is. Taking over is safe anyway,
because handlers are themselves keyed: they find the reservation or order the first
attempt already created instead of making a second one.
The same key with a different request body is rejected with 422.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import threading
import time
from dataclasses import dataclass

from psycopg.types.json import Jsonb

from . import db
from .errors import AppError, IdempotencyKeyReused, MissingIdempotencyKey, RequestInProgress
from .faults import SimulatedCrash

CLAIM_LEASE_S = 15
MAX_WAIT_S = 20.0
POLL_S = 0.05


@dataclass(frozen=True)
class Response:
    status: int
    body: dict


def execute(scope: str, key: str | None, payload: dict, owner: str, handler) -> Response:
    if not key or len(key) > 200:
        raise MissingIdempotencyKey("send a unique Idempotency-Key header (max 200 chars)")
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    deadline = time.monotonic() + MAX_WAIT_S

    while True:
        row = _claim(scope, key, digest, owner)
        if row is None:                       # we own the key now
            return _run(scope, key, owner, handler)
        if row["request_hash"] != digest:
            raise IdempotencyKeyReused("this key was used with a different request body")
        if row["state"] == "DONE":
            return Response(row["response_code"], row["response_body"])
        if _take_over(scope, key, owner):     # the first caller died mid-request
            return _run(scope, key, owner, handler)
        if time.monotonic() > deadline:
            raise RequestInProgress("the first request with this key is still running")
        time.sleep(POLL_S)


def _run(scope, key, owner, handler) -> Response:
    done = threading.Event()
    threading.Thread(target=_keep_claim, args=(scope, key, owner, done), daemon=True).start()
    try:
        resp = _call(scope, key, owner, handler)
    finally:
        done.set()                            # stop renewing (a crash stops it too)
    return _store(scope, key, owner, resp)


def _call(scope, key, owner, handler) -> Response:
    try:
        return handler()
    except AppError as exc:
        if not exc.store:                     # "busy, try again": the retry must run again
            _forget(scope, key, owner)
            raise
        return Response(exc.status, exc.body())   # a business answer (e.g. 409): keep it
    except SimulatedCrash:
        raise                                 # behave like kill -9: leave the claim as is
    except BaseException:
        _forget(scope, key, owner)            # unexpected failure: let a retry run again
        raise


def _keep_claim(scope, key, owner, done: threading.Event) -> None:
    """Push our claim's lease forward while the handler is still running."""
    while not done.wait(CLAIM_LEASE_S / 3):
        with contextlib.suppress(Exception):  # a missed renewal only risks a safe take-over
            db.fetch_one(
                """UPDATE idempotency_keys SET lease_until = now() + make_interval(secs => %s)
                   WHERE scope = %s AND key = %s AND owner = %s AND state = 'IN_PROGRESS'
                   RETURNING key""",
                (CLAIM_LEASE_S, scope, key, owner))


def _claim(scope, key, digest, owner) -> dict | None:
    """None if we inserted the key; otherwise the existing row."""
    with db.transaction() as cur:
        cur.execute(
            """INSERT INTO idempotency_keys (scope, key, request_hash, state, owner, lease_until)
               VALUES (%s, %s, %s, 'IN_PROGRESS', %s, now() + make_interval(secs => %s))
               ON CONFLICT DO NOTHING
               RETURNING key""",
            (scope, key, digest, owner, CLAIM_LEASE_S),
        )
        if cur.fetchone():
            return None
        cur.execute("SELECT * FROM idempotency_keys WHERE scope = %s AND key = %s", (scope, key))
        return cur.fetchone()


def _take_over(scope, key, owner) -> bool:
    row = db.fetch_one(
        """UPDATE idempotency_keys
           SET owner = %s, lease_until = now() + make_interval(secs => %s)
           WHERE scope = %s AND key = %s AND state = 'IN_PROGRESS' AND lease_until < now()
           RETURNING key""",
        (owner, CLAIM_LEASE_S, scope, key),
    )
    return row is not None


def _store(scope, key, owner, resp: Response) -> Response:
    """Save our response. If our claim was taken over meanwhile, the stored one wins."""
    saved = db.fetch_one(
        """UPDATE idempotency_keys
           SET state = 'DONE', response_code = %s, response_body = %s, lease_until = NULL
           WHERE scope = %s AND key = %s AND owner = %s
           RETURNING key""",
        (resp.status, Jsonb(resp.body), scope, key, owner),
    )
    if saved:
        return resp
    row = db.fetch_one("SELECT * FROM idempotency_keys WHERE scope = %s AND key = %s",
                       (scope, key))
    if row and row["state"] == "DONE":
        return Response(row["response_code"], row["response_body"])
    return resp


def _forget(scope, key, owner) -> None:
    with contextlib.suppress(Exception):  # the claim lease will expire anyway
        db.fetch_one(
            """DELETE FROM idempotency_keys
               WHERE scope = %s AND key = %s AND owner = %s AND state = 'IN_PROGRESS'
               RETURNING key""",
            (scope, key, owner),
        )
