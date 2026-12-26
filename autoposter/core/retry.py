"""Retry backoff with full jitter, Retry-After parsing, and quota reset helpers."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

from autoposter.core.schedule import ensure_aware, format_utc, parse_utc

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Parse HTTP Retry-After header (delta seconds or HTTP-date)."""
    if not value:
        return None
    stripped = value.strip()
    try:
        seconds = float(stripped)
        return max(0.0, seconds)
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(stripped)
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        ref = now if now is not None else datetime.now(UTC)
        delta = (target.astimezone(UTC) - ensure_aware(ref).astimezone(UTC)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError):
        return None


def full_jitter_backoff(
    attempt: int,
    *,
    base_seconds: float = 2.0,
    cap_seconds: float = 300.0,
    retry_after_seconds: float | None = None,
    rng: random.Random | None = None,
) -> float:
    """Return full-jitter backoff: random(0, min(cap, base * 2**attempt)).

    Honours Retry-After when it is larger than the computed delay.
    """
    exp = min(cap_seconds, base_seconds * (2 ** max(0, attempt)))
    chooser = rng.uniform if rng is not None else random.uniform
    jittered = chooser(0.0, exp)
    if retry_after_seconds is not None:
        return max(jittered, retry_after_seconds)
    return jittered


def next_pacific_midnight_utc(now: datetime) -> str:
    """Return the next midnight America/Los_Angeles expressed as UTC text."""
    pacific_now = ensure_aware(now).astimezone(PACIFIC_TZ)
    tomorrow = pacific_now.date() + timedelta(days=1)
    midnight = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 0, 5, 0, tzinfo=PACIFIC_TZ)
    return format_utc(midnight)


def next_rolling_24h_utc(oldest_usage_utc: str, now: datetime) -> str:
    """Return when the oldest rolling-24h usage entry ages out (with 1m buffer)."""
    candidate = parse_utc(oldest_usage_utc) + timedelta(hours=24, minutes=1)
    min_wait = ensure_aware(now).astimezone(UTC) + timedelta(minutes=1)
    return format_utc(max(candidate, min_wait))
