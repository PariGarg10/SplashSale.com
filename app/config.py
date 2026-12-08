"""Settings, read once from environment variables. Defaults suit local development."""
import os
import socket
from dataclasses import dataclass


def _get(name: str, default, cast=str):
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    if cast is bool:
        return raw.lower() in ("1", "true", "yes", "on")
    return cast(raw)


@dataclass(frozen=True)
class Settings:
    database_url: str
    replica_id: str
    payment_url: str
    payment_timeout_s: float
    reservation_ttl_s: int
    lease_s: int
    reaper_interval_s: float
    recovery_interval_s: float
    run_workers: bool
    allow_payment_hint: bool
    db_pool_size: int
    key_retention_h: float


def load() -> Settings:
    return Settings(
        database_url=_get("DATABASE_URL", "postgresql://splashsale:splashsale@localhost:5433/splashsale"),
        replica_id=_get("REPLICA_ID", socket.gethostname()),
        payment_url=_get("PAYMENT_URL", "http://localhost:9000"),
        payment_timeout_s=_get("PAYMENT_TIMEOUT_S", 1.5, float),
        reservation_ttl_s=_get("RESERVATION_TTL_S", 300, int),
        lease_s=_get("LEASE_S", 15, int),
        reaper_interval_s=_get("REAPER_INTERVAL_S", 1.0, float),
        recovery_interval_s=_get("RECOVERY_INTERVAL_S", 2.0, float),
        run_workers=_get("RUN_WORKERS", True, bool),
        allow_payment_hint=_get("ALLOW_PAYMENT_HINT", False, bool),
        db_pool_size=_get("DB_POOL_SIZE", 20, int),
        key_retention_h=_get("IDEMPOTENCY_RETENTION_H", 24, float),
    )


settings = load()
