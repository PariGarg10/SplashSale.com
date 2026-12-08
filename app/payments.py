"""Client for the payment provider.

A timeout is neither success nor failure, so `charge` can return UNKNOWN. Every call uses
the same idempotency key per order (`payment_key`), so repeating a call never charges twice.
"""
from __future__ import annotations

from typing import Protocol

import httpx

CHARGED, DECLINED, UNKNOWN = "charged", "declined", "unknown"


class PaymentGateway(Protocol):
    def charge(self, key: str, amount_minor: int, hint: str | None = None) -> str:
        """CHARGED, DECLINED or UNKNOWN."""

    def lookup(self, key: str) -> str | None:
        """'charged' | 'declined' | 'voided' | 'refunded' | 'not_found', or None if unreachable."""

    def void(self, key: str) -> str | None:
        """Block the key so a late charge cannot land. Returns the key's final state."""

    def refund(self, key: str) -> str | None:
        """'refunded', or None if the provider could not be reached."""


class HttpPaymentGateway:
    def __init__(self, base_url: str, timeout_s: float):
        self._http = httpx.Client(base_url=base_url, timeout=timeout_s)

    def charge(self, key, amount_minor, hint=None):
        headers = {"X-Force-Outcome": hint} if hint else {}
        try:
            r = self._http.post("/charges", json={"key": key, "amount_minor": amount_minor},
                                headers=headers)
        except httpx.HTTPError:
            return UNKNOWN          # timed out or never connected: we cannot know
        if r.status_code >= 500:
            return UNKNOWN
        status = r.json().get("status")
        if status == CHARGED:
            return CHARGED
        if status in (DECLINED, "voided"):
            return DECLINED
        return UNKNOWN

    def lookup(self, key):
        return self._call("GET", f"/charges/{key}", missing="not_found")

    def void(self, key):
        return self._call("POST", f"/charges/{key}/void")

    def refund(self, key):
        return self._call("POST", f"/charges/{key}/refund")

    def _call(self, method, path, missing=None):
        try:
            r = self._http.request(method, path)
        except httpx.HTTPError:
            return None
        if r.status_code == 404 and missing:
            return missing
        if r.status_code >= 400:
            return None
        return r.json().get("status")
