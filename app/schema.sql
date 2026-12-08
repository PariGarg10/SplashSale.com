-- SplashSale.com schema. Every statement is idempotent, so both replicas can run it on start-up
-- (they take an advisory lock first, see db.apply_schema).

CREATE TABLE IF NOT EXISTS nodes (
    id    TEXT PRIMARY KEY,
    kind  TEXT NOT NULL CHECK (kind IN ('warehouse', 'store')),
    x_km  DOUBLE PRECISION NOT NULL,
    y_km  DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS skus (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    price_minor INTEGER NOT NULL CHECK (price_minor >= 0)
);

-- One row per (sku, node, bucket). Most pairs have one bucket (0). Hot SKUs are split
-- into several buckets so that concurrent buyers lock different rows.
--   on_hand  : units at the node when the sale started (never changes during the sale)
--   safety   : units kept back for in-store shoppers; online orders cannot take them
--   reserved : units held by carts or by checkouts in progress
--   sold     : units allocated to confirmed orders
CREATE TABLE IF NOT EXISTS stock (
    sku       TEXT     NOT NULL REFERENCES skus(id),
    node_id   TEXT     NOT NULL REFERENCES nodes(id),
    bucket    SMALLINT NOT NULL DEFAULT 0,
    on_hand   INTEGER  NOT NULL CHECK (on_hand >= 0),
    safety    INTEGER  NOT NULL DEFAULT 0 CHECK (safety >= 0),
    reserved  INTEGER  NOT NULL DEFAULT 0 CHECK (reserved >= 0),
    sold      INTEGER  NOT NULL DEFAULT 0 CHECK (sold >= 0),
    available INTEGER  GENERATED ALWAYS AS (GREATEST(on_hand - safety, 0) - reserved - sold) STORED,
    PRIMARY KEY (sku, node_id, bucket),
    -- Last line of defence: the database itself refuses any write that would oversell
    -- or dip into safety stock, even if application code had a bug.
    CONSTRAINT no_oversell CHECK (reserved + sold <= GREATEST(on_hand - safety, 0))
);

CREATE TABLE IF NOT EXISTS reservations (
    id              UUID PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL
                    CHECK (status IN ('HELD', 'CHECKOUT', 'COMMITTED', 'RELEASED', 'EXPIRED')),
    lines           JSONB NOT NULL,
    ship_x_km       DOUBLE PRECISION NOT NULL,
    ship_y_km       DOUBLE PRECISION NOT NULL,
    plan            JSONB NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ NOT NULL,
    closed_at       TIMESTAMPTZ
);
-- The expiry reaper only ever looks at live holds, so keep that index small.
CREATE INDEX IF NOT EXISTS reservations_due ON reservations (expires_at) WHERE status = 'HELD';

CREATE TABLE IF NOT EXISTS reservation_items (
    reservation_id UUID     NOT NULL REFERENCES reservations(id),
    sku            TEXT     NOT NULL,
    node_id        TEXT     NOT NULL,
    bucket         SMALLINT NOT NULL,
    qty            INTEGER  NOT NULL CHECK (qty > 0),
    PRIMARY KEY (reservation_id, sku, node_id, bucket),
    FOREIGN KEY (sku, node_id, bucket) REFERENCES stock (sku, node_id, bucket)
);

-- The order row is also the saga log: `status` says which step runs next.
CREATE TABLE IF NOT EXISTS orders (
    id              UUID PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    reservation_id  UUID NOT NULL UNIQUE REFERENCES reservations(id),
    status          TEXT NOT NULL CHECK (status IN (
                        'PENDING', 'PAID', 'PAYMENT_UNKNOWN', 'REFUND_PENDING',
                        'CONFIRMED', 'PAYMENT_DECLINED', 'PAYMENT_FAILED', 'REFUNDED')),
    amount_minor    BIGINT NOT NULL CHECK (amount_minor >= 0),
    payment_key     TEXT   NOT NULL UNIQUE,
    payment_hint    TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    lease_owner     TEXT,
    lease_until     TIMESTAMPTZ,
    next_run_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS orders_active ON orders (next_run_at)
    WHERE status IN ('PENDING', 'PAID', 'PAYMENT_UNKNOWN', 'REFUND_PENDING');

CREATE TABLE IF NOT EXISTS shipments (
    order_id UUID    NOT NULL REFERENCES orders(id),
    node_id  TEXT    NOT NULL REFERENCES nodes(id),
    sku      TEXT    NOT NULL REFERENCES skus(id),
    qty      INTEGER NOT NULL CHECK (qty > 0),
    PRIMARY KEY (order_id, node_id, sku)
);

-- Append-only history of every saga transition (who moved it, when, why).
CREATE TABLE IF NOT EXISTS order_events (
    id          BIGSERIAL PRIMARY KEY,
    order_id    UUID NOT NULL REFERENCES orders(id),
    from_status TEXT,
    to_status   TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    replica     TEXT NOT NULL,
    at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS order_events_by_order ON order_events (order_id, id);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    scope         TEXT NOT NULL,
    key           TEXT NOT NULL,
    request_hash  TEXT NOT NULL,
    state         TEXT NOT NULL CHECK (state IN ('IN_PROGRESS', 'DONE')),
    owner         TEXT,
    lease_until   TIMESTAMPTZ,
    response_code INTEGER,
    response_body JSONB,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, key)
);
-- For the cleanup worker: finished keys, oldest first.
CREATE INDEX IF NOT EXISTS idempotency_keys_done ON idempotency_keys (created_at) WHERE state = 'DONE';

CREATE TABLE IF NOT EXISTS replicas (
    id         TEXT PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen  TIMESTAMPTZ NOT NULL DEFAULT now()
);
