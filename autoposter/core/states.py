"""Strict job state machine enforcing allowed transitions and invariants."""

from __future__ import annotations

from autoposter.core.models import JobStatus


class InvalidStateTransitionError(ValueError):
    """Raised when code attempts an illegal target status transition."""


ALLOWED_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.DRAFT: frozenset(
        {
            JobStatus.QUEUED,
            JobStatus.PAUSED_USER_ACTION,
            JobStatus.FAILED,
            JobStatus.SKIPPED,
        }
    ),
    JobStatus.QUEUED: frozenset(
        {
            JobStatus.VALIDATING,
            JobStatus.PAUSED_USER_ACTION,
            JobStatus.FAILED,
            JobStatus.SKIPPED,
        }
    ),
    JobStatus.VALIDATING: frozenset(
        {
            JobStatus.QUEUED,
            JobStatus.UPLOADING,
            JobStatus.PAUSED_USER_ACTION,
            JobStatus.NEEDS_REVIEW,
            JobStatus.FAILED,
            JobStatus.SKIPPED,
        }
    ),
    JobStatus.UPLOADING: frozenset(
        {
            JobStatus.QUEUED,
            JobStatus.PROCESSING,
            JobStatus.PUBLISHED,
            JobStatus.PAUSED_USER_ACTION,
            JobStatus.NEEDS_REVIEW,
            JobStatus.FAILED,
        }
    ),
    JobStatus.PROCESSING: frozenset(
        {
            JobStatus.PUBLISHED,
            JobStatus.PAUSED_USER_ACTION,
            JobStatus.NEEDS_REVIEW,
            JobStatus.FAILED,
        }
    ),
    JobStatus.PAUSED_USER_ACTION: frozenset(
        {
            JobStatus.QUEUED,
            JobStatus.PROCESSING,
            JobStatus.PUBLISHED,
            JobStatus.NEEDS_REVIEW,
            JobStatus.FAILED,
            JobStatus.SKIPPED,
        }
    ),
    JobStatus.NEEDS_REVIEW: frozenset(
        {
            JobStatus.PUBLISHED,
            JobStatus.QUEUED,
            JobStatus.SKIPPED,
        }
    ),
    JobStatus.FAILED: frozenset(
        {
            JobStatus.QUEUED,
            JobStatus.SKIPPED,
        }
    ),
    JobStatus.PUBLISHED: frozenset(),
    JobStatus.SKIPPED: frozenset(),
}

WAITING_STATUSES: frozenset[JobStatus] = frozenset(
    {
        JobStatus.DRAFT,
        JobStatus.QUEUED,
        JobStatus.PAUSED_USER_ACTION,
        JobStatus.NEEDS_REVIEW,
        JobStatus.FAILED,
    }
)


def can_transition(from_status: JobStatus, to_status: JobStatus) -> bool:
    """Return True if transitioning from_status -> to_status is permitted."""
    return to_status in ALLOWED_TRANSITIONS[from_status]


def validate_transition(
    from_status: JobStatus,
    to_status: JobStatus,
    *,
    pause_reason: str | None = None,
    published_at: str | None = None,
) -> None:
    """Raise InvalidStateTransitionError if the transition or invariants are invalid."""
    if not can_transition(from_status, to_status):
        raise InvalidStateTransitionError(
            f"Illegal status transition: {from_status.value} -> {to_status.value}"
        )
    if to_status == JobStatus.PAUSED_USER_ACTION and not pause_reason:
        raise InvalidStateTransitionError(
            "Transition to paused_user_action requires a non-empty pause_reason."
        )
    if to_status == JobStatus.PUBLISHED and not published_at:
        raise InvalidStateTransitionError(
            "Transition to published requires a non-empty published_at UTC timestamp."
        )
