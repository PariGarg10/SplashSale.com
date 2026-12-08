"""Crash injection for testing saga recovery.

Set CRASH_AT=<point> (and optionally CRASH_RATE=0.2) on one replica and it kills itself
with SIGKILL when a checkout reaches that point, exactly like `kill -9` from outside.
Tests use arm() instead, which raises SimulatedCrash so the test process survives.
"""
import os
import random
import signal

POINTS = ("before_charge", "after_charge", "before_allocate", "before_response")


class SimulatedCrash(BaseException):
    """BaseException on purpose: ordinary `except Exception` cleanup must not catch it,
    just as no cleanup code runs after a real kill -9."""


_armed: str | None = os.getenv("CRASH_AT") or None
_rate: float = float(os.getenv("CRASH_RATE", "1.0"))
_raise_instead_of_kill = False


def arm(point: str | None) -> None:
    """Test helper: the next time `point` is reached, raise SimulatedCrash."""
    global _armed, _rate, _raise_instead_of_kill
    if point is not None and point not in POINTS:
        raise ValueError(f"unknown crash point {point}")
    _armed, _rate, _raise_instead_of_kill = point, 1.0, True


def point(name: str) -> None:
    if _armed != name or random.random() >= _rate:
        return
    if _raise_instead_of_kill:
        arm(None)
        raise SimulatedCrash(name)
    os.kill(os.getpid(), signal.SIGKILL)
