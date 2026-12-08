"""Prometheus metrics, exposed at GET /metrics."""
from prometheus_client import Counter, Gauge, Histogram

RESERVATIONS = Counter("splashsale_reservations_total", "Reservation attempts by outcome", ["outcome"])
ORDERS = Counter("splashsale_orders_total", "Orders reaching a terminal state", ["status"])
EXPIRED = Counter("splashsale_holds_expired_total", "Holds released by the expiry reaper")
RECOVERED = Counter("splashsale_orders_recovered_total", "Orders resumed by the recovery worker")
KEYS_DELETED = Counter("splashsale_idempotency_keys_deleted_total",
                       "Finished idempotency keys deleted after the retention window")
BUSY = Counter("splashsale_busy_total",
               "Requests that lost every stock race while stock still existed (503 BUSY, not 409)")
STOCK_RACES = Counter("splashsale_stock_races_total", "Plans retried because stock moved underneath")
STUCK_UNKNOWN = Gauge("splashsale_stuck_unknown_orders",
                      "PAYMENT_UNKNOWN orders past 10 checks or 10 minutes (need a human)")
SHIPMENTS = Histogram("splashsale_shipments_per_order", "Shipments per planned order",
                      buckets=(1, 2, 3, 4, 5))
LATENCY = Histogram("splashsale_request_seconds", "Request latency", ["route"],
                    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5))
