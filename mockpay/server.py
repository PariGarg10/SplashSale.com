"""Mock payment provider.

Outcomes are decided by a hash of (seed, key), so a run can be repeated exactly:
  15% declined, 5% time out, the rest charged.
A time-out sleeps longer than the client waits, and in half of those cases the card *is*
charged before the sleep: the caller really cannot know what happened.
Charges are idempotent by key, like a real provider: the same key never charges twice.
State lives in memory; it is a test double, not a ledger.
"""
import asyncio
import hashlib
import os

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

SEED = os.getenv("MOCKPAY_SEED", "splashsale")
DECLINE_RATE = float(os.getenv("DECLINE_RATE", "0.15"))
TIMEOUT_RATE = float(os.getenv("TIMEOUT_RATE", "0.05"))
TIMEOUT_SLEEP_S = float(os.getenv("TIMEOUT_SLEEP_S", "4"))
LATENCY_S = float(os.getenv("LATENCY_S", "0.02"))

app = FastAPI(title="mock payment provider")
charges: dict[str, dict] = {}


class ChargeIn(BaseModel):
    key: str
    amount_minor: int


def roll(key: str, salt: str = "") -> float:
    digest = hashlib.sha256(f"{SEED}:{salt}:{key}".encode()).hexdigest()
    return int(digest[:8], 16) / 0x1_0000_0000


def decide(key: str, forced: str | None) -> str:
    if forced in ("charge", "decline", "timeout"):
        return forced
    r = roll(key)
    if r < DECLINE_RATE:
        return "decline"
    if r < DECLINE_RATE + TIMEOUT_RATE:
        return "timeout"
    return "charge"


@app.post("/charges")
async def charge(body: ChargeIn, x_force_outcome: str | None = Header(None)):
    if body.key in charges:
        return charges[body.key]
    await asyncio.sleep(LATENCY_S)
    if body.key in charges:          # voided (or charged) while we were "processing"
        return charges[body.key]
    outcome = decide(body.key, x_force_outcome)
    if outcome == "decline":
        charges[body.key] = {"status": "declined", "amount_minor": body.amount_minor}
        return charges[body.key]
    if outcome == "timeout":
        if roll(body.key, "charged-anyway") < 0.5:
            charges[body.key] = {"status": "charged", "amount_minor": body.amount_minor}
        await asyncio.sleep(TIMEOUT_SLEEP_S)
        raise HTTPException(504, "gateway timeout")
    charges[body.key] = {"status": "charged", "amount_minor": body.amount_minor}
    return charges[body.key]


@app.get("/charges/{key}")
async def lookup(key: str):
    if key not in charges:
        raise HTTPException(404, "not found")
    return charges[key]


@app.post("/charges/{key}/void")
async def void(key: str):
    """Block the key: later charges with it are refused. Returns the key's final state."""
    charges.setdefault(key, {"status": "voided", "amount_minor": 0})
    return charges[key]


@app.post("/charges/{key}/refund")
async def refund(key: str):
    entry = charges.get(key)
    if entry is None or entry["status"] not in ("charged", "refunded"):
        raise HTTPException(409, "nothing to refund")
    entry["status"] = "refunded"
    return entry


@app.get("/charges")
async def ledger():
    """Everything the provider knows. The harness uses it to check the money adds up."""
    return charges


@app.delete("/charges")
async def reset():
    """Harness only: forget everything (used when the demo data is reset)."""
    charges.clear()
    return {"status": "cleared"}


@app.get("/health")
async def health():
    return {"status": "ok"}
