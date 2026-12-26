"""Base uploader interface, outcomes, error taxonomy, and offline dry-run planners."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, ClassVar

from autoposter.core.models import (
    AdapterKind,
    Issue,
    MediaInfo,
    Platform,
    UploadJob,
    UploadPlan,
)
from autoposter.media.stream import plan_tiktok, plan_youtube


class UploaderError(RuntimeError):
    """Base error raised by upload adapters."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code or self.__class__.__name__


class TransientError(UploaderError):
    """Retryable failure before the commit point (timeout, reset, 5xx, 429)."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.retry_after_seconds = retry_after_seconds


class QuotaError(UploaderError):
    """Platform quota or rate bucket exhausted; wait until retry_at."""

    def __init__(
        self,
        message: str,
        *,
        retry_at: str | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.retry_at = retry_at


class AuthError(UploaderError):
    """Expired, revoked, or missing account authorization."""


class PermanentError(UploaderError):
    """Non-retryable validation, permission, or media failure."""


class AmbiguousCommitError(UploaderError):
    """Raised when the commit request failed without proving rejection."""


class ReconcileState(StrEnum):
    LIVE = "live"
    NOT_COMMITTED = "not_committed"
    RESUMABLE = "resumable"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class UploadOutcome:
    platform_post_id: str | None = None
    platform_url: str | None = None
    published_at: str | None = None
    needs_processing: bool = True
    pause_reason: str | None = None
    warnings: list[Issue] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class PollOutcome:
    status: str  # "processing" | "published" | "failed" | "paused_user_action"
    platform_post_id: str | None = None
    platform_url: str | None = None
    published_at: str | None = None
    pause_reason: str | None = None
    message: str = ""
    warnings: list[Issue] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ReconcileOutcome:
    state: ReconcileState
    resume_offset: int | None = None
    platform_post_id: str | None = None
    platform_url: str | None = None
    published_at: str | None = None
    message: str = ""


class UploadContext(ABC):
    """Persistence hooks passed to adapters; adapters never import the DB layer."""

    @abstractmethod
    async def save_session(
        self,
        *,
        session_uri: str | None = None,
        session_ref: str | None = None,
        session_expires_at: str | None = None,
    ) -> None: ...

    @abstractmethod
    async def save_progress(self, bytes_sent: int) -> None: ...

    @abstractmethod
    async def mark_commit_sent(self) -> None: ...

    @abstractmethod
    async def mark_confirmed(self) -> None: ...

    async def record_usage(self, bucket: str, amount: int = 1) -> None:
        """Optional hook for recording local API usage estimates (no-op in simple fakes)."""
        return None


class BaseUploader(ABC):
    """Common contract implemented by every platform adapter and FakeUploader."""

    platform: ClassVar[Platform]

    @abstractmethod
    def validate(self, job: UploadJob, media: MediaInfo) -> list[Issue]: ...

    @abstractmethod
    def plan(self, job: UploadJob, media: MediaInfo) -> UploadPlan: ...

    @abstractmethod
    async def preflight(self, job: UploadJob) -> None: ...

    @abstractmethod
    async def upload(self, job: UploadJob, ctx: UploadContext) -> UploadOutcome: ...

    @abstractmethod
    async def poll(self, job: UploadJob) -> PollOutcome: ...

    @abstractmethod
    async def reconcile(self, job: UploadJob) -> ReconcileOutcome: ...


def build_offline_plan(
    job: UploadJob,
    media: MediaInfo,
    *,
    meta_graph_version: str | None = None,
    issues: list[Issue] | None = None,
) -> UploadPlan:
    """Build an exact redacted UploadPlan offline for Phase 0 dry runs."""
    plan_issues = list(issues) if issues is not None else []
    if job.platform == Platform.YOUTUBE:
        ranges = plan_youtube(media.file_size, job.chunk_size_mb)
        body: dict[str, Any] = {
            "snippet": {
                "title": job.options.get("title", job.title),
                "description": job.options.get("description")
                if job.options.get("description") is not None
                else job.description,
                "tags": job.options.get("tags") or [],
                "categoryId": job.options.get("category_id", "22"),
            },
            "status": {
                "privacyStatus": job.effective_privacy,
                "selfDeclaredMadeForKids": job.options.get("made_for_kids"),
                "containsSyntheticMedia": job.ai_generated,
            },
        }
        return UploadPlan(
            platform=Platform.YOUTUBE,
            adapter=AdapterKind.OFFICIAL,
            account_label=job.account_display_name,
            requested_privacy=job.requested_privacy.value,
            effective_privacy=job.effective_privacy,
            safe_mode=job.safe_mode,
            endpoints=[
                "POST https://www.googleapis.com/upload/youtube/v3/videos"
                "?uploadType=resumable&part=snippet,status"
            ],
            request_body=body,
            chunk_plan={
                "chunk_size_mib": max(1, job.chunk_size_mb),
                "chunk_count": len(ranges),
                "first_range": list(ranges[0]),
                "last_range": list(ranges[-1]),
            },
            issues=plan_issues,
        )

    if job.platform == Platform.FACEBOOK:
        version = meta_graph_version or "<META_GRAPH_VERSION>"
        mode = job.options.get("mode", "reel")
        if mode == "reel":
            endpoints = [
                f"POST https://graph.facebook.com/{version}/<page_id>/video_reels (start)",
                "POST <upload_url> (streamed from offset)",
                f"POST https://graph.facebook.com/{version}/<page_id>/video_reels (finish)",
            ]
            body = {
                "video_state": job.effective_privacy,
                "description": job.options.get("description")
                if job.options.get("description") is not None
                else job.description,
                "is_ai_generated": job.ai_generated,
            }
            chunk_plan: dict[str, Any] = {
                "mode": "streamed_from_offset",
                "file_size": media.file_size,
            }
        else:
            endpoints = [
                f"POST https://graph.facebook.com/{version}/<app_id>/uploads",
                f"POST https://graph.facebook.com/{version}/upload:<session>",
                f"POST https://graph-video.facebook.com/{version}/<page_id>/videos",
            ]
            body = {
                "description": job.options.get("description")
                if job.options.get("description") is not None
                else job.description,
                "published": job.effective_privacy == "PUBLISHED",
            }
            chunk_plan = {"mode": "resumable_handle", "file_size": media.file_size}
        return UploadPlan(
            platform=Platform.FACEBOOK,
            adapter=AdapterKind.OFFICIAL,
            account_label=job.account_display_name,
            requested_privacy=job.requested_privacy.value,
            effective_privacy=job.effective_privacy,
            safe_mode=job.safe_mode,
            endpoints=endpoints,
            request_body=body,
            chunk_plan=chunk_plan,
            issues=plan_issues,
        )

    # TikTok
    step, count, ranges = plan_tiktok(media.file_size, job.chunk_size_mb)
    tt_mode = job.options.get("mode", "draft")
    caption = job.options.get("caption") if job.options.get("caption") is not None else job.title
    endpoint = (
        "POST https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"
        if tt_mode == "draft"
        else "POST https://open.tiktokapis.com/v2/post/publish/video/init/"
    )
    body = {
        "source_info": {
            "source": "FILE_UPLOAD",
            "video_size": media.file_size,
            "chunk_size": step,
            "total_chunk_count": count,
        },
        "note": (
            "TikTok draft endpoint carries no caption; caption is saved for manual paste."
            if tt_mode == "draft"
            else "Direct post requires explicit UI consent."
        ),
        "caption_preview": caption,
    }
    return UploadPlan(
        platform=Platform.TIKTOK,
        adapter=AdapterKind.OFFICIAL,
        account_label=job.account_display_name,
        requested_privacy=job.requested_privacy.value,
        effective_privacy=job.effective_privacy,
        safe_mode=job.safe_mode,
        endpoints=[endpoint],
        request_body=body,
        chunk_plan={
            "chunk_size_bytes": step,
            "total_chunk_count": count,
            "first_range": list(ranges[0]),
            "last_range": list(ranges[-1]),
        },
        issues=plan_issues,
    )
