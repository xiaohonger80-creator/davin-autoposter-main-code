"""State machine, Safe Mode privacy mapping, and schedule/clock tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from autoposter.config import Settings
from autoposter.core.models import IssueLevel, JobStatus, Platform, Privacy, TikTokMode
from autoposter.core.safety import (
    assert_not_public_in_safe_mode,
    is_safe_mode,
    resolve_effective_privacy,
)
from autoposter.core.schedule import (
    FakeClock,
    compute_staggered_times,
    ensure_aware,
    format_utc,
    is_missed,
    parse_utc,
    to_display_tz,
)
from autoposter.core.states import InvalidStateTransitionError, validate_transition


def test_illegal_state_transitions_and_invariants() -> None:
    validate_transition(JobStatus.QUEUED, JobStatus.VALIDATING)
    validate_transition(
        JobStatus.UPLOADING,
        JobStatus.PUBLISHED,
        published_at="2026-12-26T00:00:00Z",
    )
    validate_transition(
        JobStatus.QUEUED,
        JobStatus.PAUSED_USER_ACTION,
        pause_reason="missed_schedule",
    )

    with pytest.raises(InvalidStateTransitionError):
        validate_transition(JobStatus.PUBLISHED, JobStatus.QUEUED)
    with pytest.raises(InvalidStateTransitionError):
        validate_transition(JobStatus.SKIPPED, JobStatus.QUEUED)
    with pytest.raises(InvalidStateTransitionError):
        validate_transition(
            JobStatus.QUEUED,
            JobStatus.PUBLISHED,
            published_at="2026-12-26T00:00:00Z",
        )
    with pytest.raises(InvalidStateTransitionError):
        validate_transition(JobStatus.QUEUED, JobStatus.PAUSED_USER_ACTION)
    with pytest.raises(InvalidStateTransitionError):
        validate_transition(JobStatus.UPLOADING, JobStatus.PUBLISHED)


def test_safe_mode_gate_requires_both_flags() -> None:
    locked = Settings(_env_file=None, safe_mode_lock=True)
    unlocked = Settings(_env_file=None, safe_mode_lock=False)
    assert is_safe_mode(locked, production_mode_setting=False) is True
    assert is_safe_mode(locked, production_mode_setting=True) is True
    assert is_safe_mode(unlocked, production_mode_setting=False) is True
    assert is_safe_mode(unlocked, production_mode_setting=True) is False


@pytest.mark.parametrize(
    ("platform", "requested", "safe_mode", "tiktok_mode", "expected"),
    [
        (Platform.YOUTUBE, Privacy.PUBLIC, True, TikTokMode.DRAFT, "private"),
        (Platform.YOUTUBE, Privacy.PUBLIC, False, TikTokMode.DRAFT, "public"),
        (Platform.YOUTUBE, Privacy.DRAFT, True, TikTokMode.DRAFT, "private"),
        (Platform.YOUTUBE, Privacy.UNLISTED, True, TikTokMode.DRAFT, "unlisted"),
        (Platform.FACEBOOK, Privacy.PUBLIC, True, TikTokMode.DRAFT, "DRAFT"),
        (Platform.FACEBOOK, Privacy.PUBLIC, False, TikTokMode.DRAFT, "PUBLISHED"),
        (Platform.FACEBOOK, Privacy.PRIVATE, False, TikTokMode.DRAFT, "DRAFT"),
        (Platform.FACEBOOK, Privacy.UNLISTED, False, TikTokMode.DRAFT, "DRAFT"),
        (Platform.TIKTOK, Privacy.PUBLIC, True, TikTokMode.DRAFT, "inbox"),
        (Platform.TIKTOK, Privacy.PUBLIC, False, TikTokMode.DRAFT, "inbox"),
        (Platform.TIKTOK, Privacy.PUBLIC, True, TikTokMode.DIRECT, "SELF_ONLY"),
        (Platform.TIKTOK, Privacy.PRIVATE, False, TikTokMode.DIRECT, "SELF_ONLY"),
        (Platform.TIKTOK, Privacy.PUBLIC, False, TikTokMode.DIRECT, "user_choice"),
    ],
)
def test_privacy_mapping(
    platform: Platform,
    requested: Privacy,
    safe_mode: bool,
    tiktok_mode: TikTokMode,
    expected: str,
) -> None:
    effective, issues = resolve_effective_privacy(
        platform, requested, safe_mode=safe_mode, tiktok_mode=tiktok_mode
    )
    assert effective == expected
    if platform == Platform.FACEBOOK and requested == Privacy.UNLISTED:
        assert any(
            i.code == "fb_unlisted_to_draft" and i.level == IssueLevel.WARNING for i in issues
        )


def test_adapter_safe_mode_guard_blocks_public_values() -> None:
    with pytest.raises(PermissionError):
        assert_not_public_in_safe_mode(Platform.YOUTUBE, "public", safe_mode=True)
    with pytest.raises(PermissionError):
        assert_not_public_in_safe_mode(Platform.FACEBOOK, "PUBLISHED", safe_mode=True)
    with pytest.raises(PermissionError):
        assert_not_public_in_safe_mode(Platform.TIKTOK, "PUBLIC_TO_EVERYONE", safe_mode=True)
    # Allowed in production mode
    assert_not_public_in_safe_mode(Platform.YOUTUBE, "public", safe_mode=False)


def test_schedule_clock_and_timezone_conversion() -> None:
    with pytest.raises(ValueError, match="Naive datetime"):
        ensure_aware(datetime(2027, 1, 5, 19, 0, 0))

    clock = FakeClock(datetime(2027, 1, 5, 12, 0, 0, tzinfo=UTC))
    utc_str = format_utc(clock.now())
    assert utc_str == "2027-01-05T12:00:00Z"
    assert parse_utc(utc_str) == clock.now()
    assert to_display_tz(utc_str, "Asia/Phnom_Penh") == "2027-01-05T19:00:00+07:00"

    assert is_missed("2027-01-05T11:40:00Z", clock.now(), grace_minutes=15) is True
    assert is_missed("2027-01-05T11:50:00Z", clock.now(), grace_minutes=15) is False

    clock.advance(timedelta(days=2))
    staggered = compute_staggered_times(3, clock.now(), stagger_minutes=20)
    assert staggered == [
        "2027-01-07T12:00:00Z",
        "2027-01-07T12:20:00Z",
        "2027-01-07T12:40:00Z",
    ]
