from __future__ import annotations

import math
import random
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


TRANSIENT_HTTP_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Parse an HTTP Retry-After value into a non-negative number of seconds."""
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return max(0.0, (when - current).total_seconds())
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def compute_backoff_delay(
    failure_count: int,
    *,
    base_seconds: float,
    max_seconds: float,
    jitter_ratio: float = 0.0,
    retry_after_seconds: float | None = None,
    rand: Callable[[], float] | None = None,
) -> float:
    """Return the next delay from the number of consecutive failures so far.

    The first retry waits roughly ``base_seconds``; later retries double it up
    to ``max_seconds``. Jitter is applied to the exponential part only; a
    server-provided Retry-After is always treated as a lower bound.
    """
    if failure_count < 1:
        raise ValueError("failure_count must be at least 1")
    if base_seconds < 0 or max_seconds < 0:
        raise ValueError("backoff durations must be non-negative")
    if not 0 <= jitter_ratio <= 1:
        raise ValueError("jitter_ratio must be between 0 and 1")

    if base_seconds > 0:
        exponent = min(failure_count - 1, 30)
        raw = base_seconds * (2 ** exponent)
        if max_seconds > 0:
            raw = min(raw, max_seconds)
        if jitter_ratio > 0:
            rng = rand or random.random
            raw *= 1.0 + jitter_ratio * (2.0 * rng() - 1.0)
        delay = max(0.0, raw)
    else:
        delay = 0.0
    if retry_after_seconds is not None and math.isfinite(retry_after_seconds) and retry_after_seconds > 0:
        delay = max(delay, retry_after_seconds)
    return round(delay, 3)
