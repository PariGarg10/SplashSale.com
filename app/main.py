"""HTTP API. Thin on purpose: parse the request, call checkout.Shop, return the result."""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.responses import Response as RawResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field, model_validator

from . import allocation, dashboard, db, idempotency, metrics, orders, reservations
from .checkout import Shop
from .config import settings
from .errors import AppError, NotFound, OutOfStock
from .payments import HttpPaymentGateway
from .saga import SagaRunner, new_owner
from .workers import Workers

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
STATIC = Path(__file__).parent / "static"


# --- request bodies ------------------------------------------------------------------

class Line(BaseModel):
    sku: str = Field(min_length=1, max_length=64)
    qty: int = Field(ge=1, le=100)


class Location(BaseModel):
    x_km: float = Field(0.0, ge=-10_000, le=10_000)
    y_km: float = Field(0.0, ge=-10_000, le=10_000)


class ReservationIn(BaseModel):
    lines: list[Line] = Field(min_length=1, max_length=20)
    ship_to: Location = Location()


class CheckoutIn(BaseModel):
    reservation_id: UUID | None = None
    lines: list[Line] | None = Field(None, min_length=1, max_length=20)
    ship_to: Location = Location()
    # Demo only: ask the mock provider for a fixed outcome. Ignored unless ALLOW_PAYMENT_HINT.
    payment_outcome: Literal["charge", "decline", "timeout"] | None = None

    @model_validator(mode="after")
    def one_source(self):
        if (self.reservation_id is None) == (self.lines is None):
            raise ValueError("send either reservation_id or lines, not both")
        return self


# --- wiring --------------------------------------------------------------------------

runner = SagaRunner(HttpPaymentGateway(settings.payment_url, settings.payment_timeout_s),
                    settings.replica_id, settings.lease_s)
shop = Shop(runner, settings.reservation_ttl_s, settings.allow_payment_hint)
workers = Workers(runner, settings.reaper_interval_s, settings.recovery_interval_s,
                  key_retention_h=settings.key_retention_h)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_pool(settings.database_url, settings.db_pool_size)
    db.apply_schema()
    if settings.run_workers:
        workers.start()
    yield
    workers.stop()
    db.close_pool()


app = FastAPI(title="SplashSale.com", version="1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def stamp(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    route = request.scope.get("route")
    metrics.LATENCY.labels(route.path if route else "other").observe(time.perf_counter() - started)
    response.headers["X-Served-By"] = settings.replica_id
    return response


@app.exception_handler(AppError)
async def app_error(_: Request, exc: AppError):
    headers = {"Retry-After": str(exc.retry_after_s)} if exc.retry_after_s else None
    return JSONResponse(exc.body(), status_code=exc.status, headers=headers)


@app.exception_handler(RequestValidationError)
async def invalid_body(_: Request, exc: RequestValidationError):
    """Same error shape as every other answer, instead of FastAPI's {"detail": [...]}."""
    fields = [{"field": ".".join(str(p) for p in e["loc"] if p != "body") or "body",
               "problem": e["msg"]} for e in exc.errors()]
    first = fields[0] if fields else {"field": "body", "problem": "invalid"}
    return JSONResponse({"error": "INVALID_REQUEST",
                         "message": f"{first['field']}: {first['problem']}",
                         "fields": fields}, status_code=422)


def _reply(resp: idempotency.Response) -> JSONResponse:
    return JSONResponse(resp.body, status_code=resp.status)


# --- writes (all idempotent) ---------------------------------------------------------

@app.post("/reservations")
def create_reservation(body: ReservationIn, idempotency_key: str | None = Header(None)):
    lines = [(line.sku, line.qty) for line in body.lines]
    ship_to = (body.ship_to.x_km, body.ship_to.y_km)
    return _reply(idempotency.execute(
        "reservations", idempotency_key, body.model_dump(mode="json"),
        new_owner(settings.replica_id),
        lambda: shop.reserve(idempotency_key, lines, ship_to)))


@app.post("/checkout")
def checkout(body: CheckoutIn, idempotency_key: str | None = Header(None)):
    lines = [(line.sku, line.qty) for line in body.lines] if body.lines else None
    return _reply(idempotency.execute(
        "checkout", idempotency_key, body.model_dump(mode="json"),
        new_owner(settings.replica_id),
        lambda: shop.checkout(idempotency_key, reservation_id=body.reservation_id, lines=lines,
                              ship_to=(body.ship_to.x_km, body.ship_to.y_km),
                              payment_hint=body.payment_outcome)))


# --- reads ---------------------------------------------------------------------------

@app.get("/reservations/{reservation_id}")
def get_reservation(reservation_id: UUID):
    with db.transaction() as cur:
        row = reservations.get(cur, reservation_id)
    if row is None:
        raise NotFound("reservation not found")
    return reservations.to_json(row, with_plan=True)


@app.get("/orders/{order_id}")
def get_order(order_id: UUID):
    view = orders.view(order_id)
    if view is None:
        raise NotFound("order not found")
    return {**view, "history": orders.history(order_id)}


@app.get("/orders/{order_id}/explain")
def explain_order(order_id: UUID):
    """Why these nodes? The allocation reasoning saved when the stock was held."""
    row = db.fetch_one(
        """SELECT r.plan, r.lines FROM orders o JOIN reservations r ON r.id = o.reservation_id
           WHERE o.id = %s""", (order_id,))
    if row is None:
        raise NotFound("order not found")
    return {"order_id": str(order_id), "lines": row["lines"], **row["plan"]}


@app.post("/allocation/preview")
def preview(body: ReservationIn):
    """Read-only: what would we pick for this cart right now, and what would greedy pick?"""
    need = allocation.merge_lines((line.sku, line.qty) for line in body.lines)
    with db.transaction() as cur:
        nodes = reservations.candidate_nodes(cur, need, (body.ship_to.x_km, body.ship_to.y_km))
    plan = allocation.best_plan(need, nodes)
    if plan is None:
        sku = reservations.short_sku(need, nodes)
        raise OutOfStock(f"not enough stock for {sku}", sku=sku)
    return allocation.explain(need, nodes, plan, allocation.greedy(need, nodes))


@app.get("/api/dashboard")
def get_dashboard():
    return {"replica": settings.replica_id, "payment_hints": settings.allow_payment_hint,
            **dashboard.summary()}


@app.get("/api/invariants")
def get_invariants():
    return dashboard.invariants()


@app.get("/health")
def health():
    return {"status": "ok", "replica": settings.replica_id}


@app.get("/ready")
def ready():
    db.fetch_one("SELECT 1 AS ok")
    return {"status": "ready"}


@app.get("/metrics")
def prometheus():
    return RawResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")
