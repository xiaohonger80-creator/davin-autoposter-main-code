"""FakeUploader implementation for offline unit and integration tests."""

from __future__ import annotations

from typing import ClassVar

from autoposter.core.models import Issue, MediaInfo, Platform, UploadJob, UploadPlan
from autoposter.core.safety import assert_not_public_in_safe_mode
from autoposter.uploaders.base import (
    BaseUploader,
    PollOutcome,
    ReconcileOutcome,
    ReconcileState,
    UploadContext,
    UploadOutcome,
    build_offline_plan,
)


class FakeUploader(BaseUploader):
    """Configurable in-memory uploader with zero network calls."""

    platform: ClassVar[Platform] = Platform.YOUTUBE

    def __init__(
        self,
        platform: Platform = Platform.YOUTUBE,
        *,
        issues: list[Issue] | None = None,
        upload_error: Exception | None = None,
        reconcile_outcome: ReconcileOutcome | None = None,
    ) -> None:
        self._platform = platform
        self._issues = issues or []
        self._upload_error = upload_error
        self._reconcile_outcome = reconcile_outcome or ReconcileOutcome(
            state=ReconcileState.NOT_COMMITTED,
            message="FakeUploader reports nothing committed.",
        )
        self.preflight_calls = 0
        self.upload_calls = 0
        self.poll_calls = 0
        self.reconcile_calls = 0

    def validate(self, job: UploadJob, media: MediaInfo) -> list[Issue]:
        return list(self._issues)

    def plan(self, job: UploadJob, media: MediaInfo) -> UploadPlan:
        return build_offline_plan(job, media, issues=self.validate(job, media))

    async def preflight(self, job: UploadJob) -> None:
        self.preflight_calls += 1
        assert_not_public_in_safe_mode(
            job.platform, job.effective_privacy, safe_mode=job.safe_mode
        )

    async def upload(self, job: UploadJob, ctx: UploadContext) -> UploadOutcome:
        self.upload_calls += 1
        assert_not_public_in_safe_mode(
            job.platform, job.effective_privacy, safe_mode=job.safe_mode
        )
        await ctx.save_session(session_ref=f"fake-{job.target_id}")
        await ctx.save_progress(job.video_size)
        await ctx.mark_commit_sent()
        if self._upload_error is not None:
            raise self._upload_error
        await ctx.mark_confirmed()
        return UploadOutcome(
            platform_post_id=f"fake-post-{job.target_id}",
            platform_url=f"https://example.invalid/{job.platform.value}/{job.target_id}",
            needs_processing=True,
        )

    async def poll(self, job: UploadJob) -> PollOutcome:
        self.poll_calls += 1
        return PollOutcome(
            status="published",
            platform_post_id=f"fake-post-{job.target_id}",
            platform_url=f"https://example.invalid/{job.platform.value}/{job.target_id}",
            published_at="2026-12-26T00:00:00Z",
            message="FakeUploader finished processing.",
        )

    async def reconcile(self, job: UploadJob) -> ReconcileOutcome:
        self.reconcile_calls += 1
        return self._reconcile_outcome
