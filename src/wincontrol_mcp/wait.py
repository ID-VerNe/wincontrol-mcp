"""Small polling helpers for the wait_* MCP tools."""

from __future__ import annotations

import time
from typing import Callable, TypeVar

T = TypeVar("T")


def poll_until(
    probe: Callable[[], T],
    timeout: float,
    interval: float = 0.1,
) -> tuple[T, float, bool]:
    """Call ``probe`` until it returns truthy or the deadline passes.

    Returns ``(last_value, elapsed_s, timed_out)``; ``probe`` exceptions are
    treated as "not ready" so a window disappearing mid-wait is not fatal.
    """
    timeout = max(0.0, float(timeout))
    interval = max(0.02, min(float(interval), 1.0))
    started = time.monotonic()
    deadline = started + timeout
    last = None
    while True:
        try:
            last = probe()
        except Exception:
            last = None
        elapsed = time.monotonic() - started
        if last:
            return last, round(elapsed, 2), False
        if time.monotonic() >= deadline:
            return last, round(elapsed, 2), True
        time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
