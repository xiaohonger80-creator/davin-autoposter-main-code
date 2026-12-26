"""UTC timestamp handling, injectable clock, and missed-schedule helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class Clock(Protocol):
    """Injectable clock so tests can move time deterministically."""

    def now(self) -> datetime: ...


class SystemClock:
    """Production clock returning timezone-aware UTC time."""

    def now(self) -> datetime:
        return datetime.now(UTC)


class FakeClock:
    """Deterministic clock for tests."""

    def __init__(self, initial: datetime) -> None:
        self._now = ensure_aware(initial).astimezone(UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        return self._now

    def set(self, moment: datetime) -> None:
        self._now = ensure_aware(moment).astimezone(UTC)


def ensure_aware(dt: datetime) -> datetime:
    """Reject naive datetimes rather than guessing a timezone."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Naive datetime is not allowed; include a timezone offset or UTC.")
    return dt


def format_utc(dt: datetime) -> str:
    """Format an aware datetime into fixed-width UTC text YYYY-MM-DDTHH:MM:SSZ."""
    return ensure_aware(dt).astimezone(UTC).strftime(UTC_FORMAT)


def parse_utc(text: str) -> datetime:
    """Parse fixed-width UTC text back into an aware datetime."""
    parsed = datetime.strptime(text, UTC_FORMAT)
    return parsed.replace(tzinfo=UTC)


def to_display_tz(utc_text: str, tz_name: str) -> str:
    """Format a stored UTC timestamp in the user's local display timezone."""
    dt = parse_utc(utc_text).astimezone(ZoneInfo(tz_name))
    return dt.isoformat(timespec="seconds")


def is_missed(scheduled_utc: str | None, now: datetime, grace_minutes: int) -> bool:
    """Return True if a scheduled timestamp is older than now - grace_minutes."""
    if scheduled_utc is None:
        return False
    scheduled = parse_utc(scheduled_utc)
    cutoff = ensure_aware(now).astimezone(UTC) - timedelta(minutes=grace_minutes)
    return scheduled < cutoff


def compute_staggered_times(count: int, now: datetime, stagger_minutes: int) -> list[str]:
    """Spread missed posts forward from now by stagger_minutes intervals."""
    base = ensure_aware(now).astimezone(UTC)
    return [format_utc(base + timedelta(minutes=i * stagger_minutes)) for i in range(count)]
