"""Asyncio DB-polling worker with leases, recovery, retry, missed schedules, and notifications."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx

from autoposter.auth.token_store import TokenStore
from autoposter.config import MissedPolicy, Settings
from autoposter.core.models import (
    CommitState,
    JobStatus,
    PauseReason,
    Platform,
    Privacy,
    TargetRecord,
    UploadJob,
)
from autoposter.core.recovery import EngineLock, SleepPreventer, recover_in_flight_jobs
from autoposter.core.retry import full_jitter_backoff
from autoposter.core.safety import is_safe_mode
from autoposter.core.schedule import Clock, SystemClock, compute_staggered_times, format_utc
from autoposter.core.service import maybe_move_post_to_posted
from autoposter.core.studio_utils import detect_disk_cleanup_candidates, is_within_night_window
from autoposter.db import repo, repo_studio
from autoposter.db.connection import backup_db
from autoposter.hardware import resolve_profile
from autoposter.paths import data_paths
from autoposter.uploaders.base import (
    AmbiguousCommitError,
    AuthError,
    BaseUploader,
    PermanentError,
    QuotaError,
    ReconcileState,
    TransientError,
    UploadContext,
)

log = logging.getLogger(__name__)
NotifyCallback = Callable[[str, str, TargetRecord], Awaitable[None]]


class DbUploadContext(UploadContext):
    """Persists session URI (encrypted), progress, and commit state before returning."""

    def __init__(
        self,
        db_path: Path,
        target_id: str,
        token_store: TokenStore,
        clock: Clock,
    ) -> None:
        self._db_path = db_path
        self._target_id = target_id
        self._tokens = token_store
        self._clock = clock
        self._started_at = time.monotonic()

    async def save_session(
        self,
        *,
        session_uri: str | None = None,
        session_ref: str | None = None,
        session_expires_at: str | None = None,
    ) -> None:
        uri_enc = self._tokens.encrypt_session_uri(session_uri) if session_uri else None
        now_utc = format_utc(self._clock.now())
        await asyncio.to_thread(
            repo.save_target_session,
            self._db_path,
            self._target_id,
            session_uri_enc=uri_enc,
            session_ref=session_ref,
            session_expires_at=session_expires_at,
            now_utc=now_utc,
        )

    async def save_progress(self, bytes_sent: int) -> None:
        now_utc = format_utc(self._clock.now())
        await asyncio.to_thread(
            repo.save_target_progress,
            self._db_path,
            self._target_id,
            bytes_sent,
            now_utc=now_utc,
        )
        rt = await asyncio.to_thread(repo_studio.get_runtime_settings, self._db_path)
        cap_mbps = float(rt.get("upload_limit_mbps") or 0.0)
        if cap_mbps > 0 and bytes_sent > 0:
            elapsed = time.monotonic() - self._started_at
            target_sec = (bytes_sent / (1024 * 1024)) / cap_mbps
            if target_sec > elapsed:
                await asyncio.sleep(min(target_sec - elapsed, 5.0))

    async def mark_commit_sent(self) -> None:
        now_utc = format_utc(self._clock.now())
        await asyncio.to_thread(
            repo.set_target_commit_state,
            self._db_path,
            self._target_id,
            CommitState.SENT,
            now_utc=now_utc,
        )

    async def mark_confirmed(self) -> None:
        now_utc = format_utc(self._clock.now())
        await asyncio.to_thread(
            repo.set_target_commit_state,
            self._db_path,
            self._target_id,
            CommitState.CONFIRMED,
            now_utc=now_utc,
        )

    async def record_usage(self, bucket: str, amount: int = 1) -> None:
        target = await asyncio.to_thread(repo.get_target, self._db_path, self._target_id)
        if target is None:
            return
        now_utc = format_utc(self._clock.now())
        await asyncio.to_thread(
            repo.record_api_usage,
            self._db_path,
            platform=target.platform,
            account_id=target.account_id,
            bucket=bucket,
            now_utc=now_utc,
            amount=amount,
        )


def apply_missed_schedule_policy(
    db_path: Path,
    settings: Settings,
    *,
    clock: Clock,
    policy_override: MissedPolicy | None = None,
) -> list[str]:
    """Handle queued targets older than MISSED_GRACE_MINUTES before claiming any job."""
    now = clock.now()
    now_utc = format_utc(now)
    cutoff_utc = format_utc(now - timedelta(minutes=settings.missed_grace_minutes))
    raw_policy = policy_override or MissedPolicy(
        repo.get_setting(db_path, "missed_policy", settings.missed_policy.value)
    )
    due_missed = repo.list_due_queued_targets(db_path, cutoff_utc=cutoff_utc)
    if not due_missed:
        return []

    actions: list[str] = []
    if raw_policy == MissedPolicy.SKIP:
        for target, _post in due_missed:
            repo.transition_target_status(
                db_path,
                target.id,
                JobStatus.SKIPPED,
                now_utc=now_utc,
                message="Skipped automatically because scheduled time was missed.",
            )
            actions.append(f"{target.id}: skipped (missed)")
    elif raw_policy == MissedPolicy.POST_WITH_DELAY_STAGGER:
        staggered = compute_staggered_times(
            len(due_missed), now, settings.missed_stagger_minutes
        )
        seen_posts: dict[str, str] = {}
        for idx, (target, post) in enumerate(due_missed):
            new_time = seen_posts.get(post.id, staggered[idx])
            seen_posts[post.id] = new_time
            repo.update_post_scheduled_at(db_path, post.id, new_time, now_utc=now_utc)
            repo.append_event(
                db_path,
                target.id,
                now_utc=now_utc,
                from_status=JobStatus.QUEUED.value,
                to_status=JobStatus.QUEUED.value,
                message=f"Missed schedule staggered forward to {new_time}.",
            )
            actions.append(f"{target.id}: staggered to {new_time}")
    else:
        for target, _post in due_missed:
            repo.transition_target_status(
                db_path,
                target.id,
                JobStatus.PAUSED_USER_ACTION,
                pause_reason=PauseReason.MISSED_SCHEDULE.value,
                now_utc=now_utc,
                message=(
                    "Missed scheduled time beyond grace period; confirm before publishing."
                ),
            )
            actions.append(f"{target.id}: paused (missed_schedule)")
    return actions


class Worker:
    """Single-process asyncio worker polling SQLite WAL."""

    def __init__(
        self,
        settings: Settings,
        db_path: Path,
        *,
        lock_path: Path,
        token_store: TokenStore,
        uploaders: dict[Platform, BaseUploader],
        clock: Clock | None = None,
        notifier: NotifyCallback | None = None,
        lease_seconds: int = 120,
    ) -> None:
        self._settings = settings
        self._db_path = db_path
        self._lock = EngineLock(lock_path)
        self._sleep_guard = SleepPreventer()
        self._tokens = token_store
        self._uploaders = uploaders
        self._clock = clock or SystemClock()
        self._notifier = notifier
        self._lease_seconds = lease_seconds
        self._worker_id = f"worker-{uuid4().hex[:8]}"
        self._stop_event = asyncio.Event()
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._profile = resolve_profile(settings)
        self._max_concurrency = max(1, self._profile.max_concurrent_uploads)
        self._last_poll_at = 0.0
        self._last_backup_day = ""
        self._last_comment_check = 0.0

    @property
    def worker_id(self) -> str:
        return self._worker_id

    def request_stop(self) -> None:
        self._stop_event.set()

    def build_upload_job(self, target_id: str) -> UploadJob | None:
        target = repo.get_target(self._db_path, target_id)
        if target is None:
            return None
        detail = repo.get_post_detail(self._db_path, target.post_id)
        if detail is None:
            return None
        account = repo.get_account_by_id(self._db_path, target.account_id)
        if account is None:
            return None
        post = detail.post
        prod_mode = bool(repo.get_setting(self._db_path, "production_mode", False))
        safe_mode = is_safe_mode(self._settings, production_mode_setting=prod_mode)
        uri_enc = repo.get_target_session_uri_enc(self._db_path, target.id)
        session_uri = self._tokens.decrypt_session_uri(uri_enc) if uri_enc else None
        opts = dict(target.options)
        if post.probe and post.probe.short_prediction and post.probe.short_prediction.likely_short:
            opts["likely_short"] = True

        return UploadJob(
            target_id=target.id,
            post_id=post.id,
            platform=target.platform,
            account_id=account.id,
            account_external_id=account.external_id,
            account_display_name=account.display_name,
            video_path=Path(post.video_path),
            video_size=post.video_size,
            thumbnail_path=Path(post.thumbnail_path) if post.thumbnail_path else None,
            title=post.title,
            description=post.description,
            hashtags=post.hashtags,
            requested_privacy=post.privacy,
            target_privacy=opts.get("privacy"),
            effective_privacy=target.effective_privacy or Privacy.PRIVATE.value,
            ai_generated=post.ai_generated,
            safe_mode=safe_mode,
            scheduled_at=post.scheduled_at,
            options=opts,
            dry_run=target.dry_run,
            chunk_size_mb=self._profile.chunk_size_mb,
            commit_state=target.commit_state,
            session_ref=target.session_ref,
            session_uri=session_uri,
            session_expires_at=target.session_expires_at,
            bytes_sent=target.bytes_sent,
        )

    async def _notify(self, event: str, message: str, target: TargetRecord) -> None:
        if self._notifier is None:
            return
        try:
            await self._notifier(event, message, target)
        except Exception as exc:
            # A failing notifier must never interrupt or fail a posting job.
            log.warning("Notifier failed for %s (%s): %s", target.id, event, exc)

    async def _dispatch_due_delayed_comments(self) -> None:
        now_m = time.monotonic()
        if now_m - self._last_comment_check < 15.0:
            return
        self._last_comment_check = now_m
        now_utc = format_utc(self._clock.now())
        due = await asyncio.to_thread(
            repo_studio.claim_due_delayed_comments, self._db_path, now_utc
        )
        if not due:
            return
        ver = self._settings.meta_graph_version or "v27.0"
        async with httpx.AsyncClient(timeout=15.0) as client:
            for item in due:
                cid = int(item["id"])
                if str(item["platform"]) != Platform.FACEBOOK.value:
                    await asyncio.to_thread(
                        repo_studio.mark_delayed_comment,
                        self._db_path,
                        cid,
                        status="failed",
                        last_error="Delayed comments currently support Facebook Pages.",
                    )
                    continue
                tok = self._tokens.get_token(int(item["account_id"]), kind="page")
                if tok is None or not tok.access_token:
                    await asyncio.to_thread(
                        repo_studio.mark_delayed_comment,
                        self._db_path,
                        cid,
                        status="failed",
                        last_error="Missing Page access token.",
                    )
                    continue
                try:
                    resp = await client.post(
                        f"https://graph.facebook.com/{ver}/{item['platform_post_id']}/comments",
                        headers={"Authorization": f"Bearer {tok.access_token}"},
                        data={"message": str(item["comment_text"])},
                    )
                    if resp.status_code == 200:
                        await asyncio.to_thread(
                            repo_studio.mark_delayed_comment,
                            self._db_path,
                            cid,
                            status="sent",
                        )
                    else:
                        await asyncio.to_thread(
                            repo_studio.mark_delayed_comment,
                            self._db_path,
                            cid,
                            status="failed",
                            last_error=f"HTTP {resp.status_code}",
                        )
                except Exception as exc:
                    await asyncio.to_thread(
                        repo_studio.mark_delayed_comment,
                        self._db_path,
                        cid,
                        status="failed",
                        last_error=str(exc)[:160],
                    )

    async def _maybe_daily_housekeeping(self, rt: dict[str, object]) -> None:
        today = self._clock.now().strftime("%Y-%m-%d")
        if today == self._last_backup_day:
            return
        self._last_backup_day = today
        paths = data_paths(self._settings.resolved_data_dir)
        if bool(rt.get("auto_daily_backup", True)):
            dest = paths.backups_dir / f"app-daily-{today}.db"
            if not dest.exists():
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(backup_db, self._db_path, dest)
                    old = sorted(paths.backups_dir.glob("app-daily-*.db"), reverse=True)
                    for stale in old[7:]:
                        with contextlib.suppress(OSError):
                            stale.unlink()
        if bool(rt.get("auto_cleanup_posted", False)):
            days = int(str(rt.get("posted_retention_days", 30)))
            info = detect_disk_cleanup_candidates(paths.root / "uploads", retention_days=days)
            for cand in info["candidates"]:
                p = Path(str(cand["path"]))
                if p.is_file() and p.parent.name == "Posted":
                    with contextlib.suppress(OSError):
                        p.unlink(missing_ok=True)

    async def run_once(self) -> int:
        """Run one recovery-aware missed-check + claim + poll cycle (returns jobs started)."""
        await asyncio.to_thread(
            apply_missed_schedule_policy, self._db_path, self._settings, clock=self._clock
        )
        await self._poll_processing_targets()
        await self._dispatch_due_delayed_comments()
        rt = await asyncio.to_thread(repo_studio.get_runtime_settings, self._db_path)
        await self._maybe_daily_housekeeping(rt)

        if bool(rt.get("queue_paused", False)):
            return 0
        if bool(rt.get("night_mode_enabled", False)):
            tz = ZoneInfo(self._settings.display_tz)
            now_hhmm = self._clock.now().astimezone(tz).strftime("%H:%M")
            if not is_within_night_window(
                now_hhmm,
                str(rt.get("night_start_hhmm", "23:00")),
                str(rt.get("night_end_hhmm", "06:00")),
            ):
                return 0

        started = 0
        while len(self._active_tasks) < self._max_concurrency and not self._stop_event.is_set():
            now = self._clock.now()
            claimed = await asyncio.to_thread(
                repo.claim_next_target,
                self._db_path,
                worker_id=self._worker_id,
                now_utc=format_utc(now),
                lease_until_utc=format_utc(now + timedelta(seconds=self._lease_seconds)),
            )
            if claimed is None:
                break
            task = asyncio.create_task(self._execute_target(claimed))
            self._active_tasks.add(task)
            task.add_done_callback(self._active_tasks.discard)
            started += 1
        return started

    async def run_forever(self, *, stop_after_idle: bool = False) -> None:
        """Acquire engine lock, recover in-flight jobs, and poll until stopped."""
        self._lock.acquire()
        try:
            actions = await recover_in_flight_jobs(
                self._db_path,
                token_store=self._tokens,
                uploaders=self._uploaders,
                build_job_fn=self.build_upload_job,
                clock=self._clock,
            )
            for action in actions:
                log.info("Boot recovery: %s", action)

            while not self._stop_event.is_set():
                started = await self.run_once()
                if stop_after_idle and started == 0 and not self._active_tasks:
                    break
                if self._active_tasks and stop_after_idle:
                    await asyncio.gather(*list(self._active_tasks), return_exceptions=True)
                    continue
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=max(0.2, float(self._settings.poll_seconds)),
                    )

            if self._active_tasks:
                for task in list(self._active_tasks):
                    task.cancel()
                await asyncio.gather(*list(self._active_tasks), return_exceptions=True)
        finally:
            self._sleep_guard.release_all()
            self._lock.release()

    async def _renew_lease_loop(self, target_id: str, done_event: asyncio.Event) -> None:
        interval = max(10.0, self._lease_seconds / 3.0)
        while not done_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(done_event.wait(), timeout=interval)
            if done_event.is_set():
                break
            now = self._clock.now()
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    repo.renew_target_lease,
                    self._db_path,
                    target_id,
                    worker_id=self._worker_id,
                    lease_until_utc=format_utc(now + timedelta(seconds=self._lease_seconds)),
                    now_utc=format_utc(now),
                )

    async def _execute_target(self, target: TargetRecord) -> None:
        now_utc = format_utc(self._clock.now())
        if target.dry_run:
            await asyncio.to_thread(
                repo.transition_target_status,
                self._db_path,
                target.id,
                JobStatus.SKIPPED,
                now_utc=now_utc,
                message="Dry-run target skipped by worker (no upload sent).",
            )
            return

        uploader = self._uploaders.get(target.platform)
        if uploader is None:
            await asyncio.to_thread(
                repo.transition_target_status,
                self._db_path,
                target.id,
                JobStatus.FAILED,
                now_utc=now_utc,
                message=f"No uploader adapter available for {target.platform.value}.",
                last_error_code="missing_adapter",
                last_error=f"No uploader adapter configured for {target.platform.value}.",
            )
            return

        job = await asyncio.to_thread(self.build_upload_job, target.id)
        if job is None:
            return

        done_event = asyncio.Event()
        lease_task = asyncio.create_task(self._renew_lease_loop(target.id, done_event))
        self._sleep_guard.acquire()
        ctx = DbUploadContext(self._db_path, target.id, self._tokens, self._clock)

        try:
            await uploader.preflight(job)
            await asyncio.to_thread(
                repo.transition_target_status,
                self._db_path,
                target.id,
                JobStatus.UPLOADING,
                now_utc=format_utc(self._clock.now()),
                message=f"Starting upload to {target.platform.value}.",
            )
            t0 = time.monotonic()
            outcome = await uploader.upload(job, ctx)
            elapsed = max(0.05, time.monotonic() - t0)
            now_utc = format_utc(self._clock.now())
            await asyncio.to_thread(
                repo_studio.record_upload_speed,
                self._db_path,
                bytes_sent=job.video_size,
                duration_sec=elapsed,
                recorded_at=now_utc,
            )
            await asyncio.to_thread(
                repo.update_target_result,
                self._db_path,
                target.id,
                platform_post_id=outcome.platform_post_id,
                platform_url=outcome.platform_url,
                published_at=outcome.published_at,
                now_utc=now_utc,
            )
            if outcome.platform_post_id and not job.session_ref:
                await asyncio.to_thread(
                    repo.save_target_session,
                    self._db_path,
                    target.id,
                    session_uri_enc=None,
                    session_ref=outcome.platform_post_id,
                    session_expires_at=None,
                    now_utc=now_utc,
                )

            for warning in outcome.warnings:
                await asyncio.to_thread(
                    repo.append_event,
                    self._db_path,
                    target.id,
                    now_utc=now_utc,
                    message=f"WARNING ({warning.code}): {warning.message}",
                )

            if outcome.pause_reason:
                updated = await asyncio.to_thread(
                    repo.transition_target_status,
                    self._db_path,
                    target.id,
                    JobStatus.PAUSED_USER_ACTION,
                    pause_reason=outcome.pause_reason,
                    now_utc=now_utc,
                    message=f"Upload delivered; awaiting user action ({outcome.pause_reason}).",
                )
                await self._notify("paused_user_action", outcome.pause_reason, updated)
            elif outcome.needs_processing:
                await asyncio.to_thread(
                    repo.transition_target_status,
                    self._db_path,
                    target.id,
                    JobStatus.PROCESSING,
                    now_utc=now_utc,
                    message="Upload complete; waiting for platform processing.",
                )
            else:
                pub_at = outcome.published_at or now_utc
                updated = await asyncio.to_thread(
                    repo.transition_target_status,
                    self._db_path,
                    target.id,
                    JobStatus.PUBLISHED,
                    published_at=pub_at,
                    now_utc=now_utc,
                    message="Published successfully.",
                )
                await asyncio.to_thread(
                    maybe_move_post_to_posted, self._db_path, target.post_id, now_utc=now_utc
                )
                await self._notify("published", f"Published to {target.platform.value}", updated)

        except AuthError as exc:
            await asyncio.to_thread(
                self._tokens.mark_reauth_required,
                job.account_id,
                now=self._clock.now(),
                message=str(exc),
            )
            latest = await asyncio.to_thread(repo.get_target, self._db_path, target.id)
            if latest is not None:
                await self._notify("paused_user_action", f"Re-login needed: {exc}", latest)

        except QuotaError as exc:
            now_utc = format_utc(self._clock.now())
            retry_at = exc.retry_at or format_utc(self._clock.now() + timedelta(hours=1))
            await asyncio.to_thread(
                repo.schedule_target_retry,
                self._db_path,
                target.id,
                retry_count=target.retry_count,  # Quota does NOT consume retry_count.
                next_retry_at=retry_at,
                error_code=exc.code,
                error_message=str(exc),
                now_utc=now_utc,
            )

        except TransientError as exc:
            now = self._clock.now()
            now_utc = format_utc(now)
            next_count = target.retry_count + 1
            if next_count > self._settings.max_retries:
                updated = await asyncio.to_thread(
                    repo.transition_target_status,
                    self._db_path,
                    target.id,
                    JobStatus.FAILED,
                    now_utc=now_utc,
                    message=f"Exceeded MAX_RETRIES ({self._settings.max_retries}): {exc}",
                    last_error_code=exc.code,
                    last_error=str(exc),
                )
                await self._notify("failed", str(exc), updated)
            else:
                delay = full_jitter_backoff(
                    target.retry_count,
                    retry_after_seconds=exc.retry_after_seconds,
                )
                retry_at = format_utc(now + timedelta(seconds=delay))
                await asyncio.to_thread(
                    repo.schedule_target_retry,
                    self._db_path,
                    target.id,
                    retry_count=next_count,
                    next_retry_at=retry_at,
                    error_code=exc.code,
                    error_message=str(exc),
                    now_utc=now_utc,
                )

        except AmbiguousCommitError as exc:
            await self._handle_ambiguous_commit(job, uploader, str(exc))

        except (PermanentError, PermissionError) as exc:
            now_utc = format_utc(self._clock.now())
            updated = await asyncio.to_thread(
                repo.transition_target_status,
                self._db_path,
                target.id,
                JobStatus.FAILED,
                now_utc=now_utc,
                message=str(exc),
                last_error_code=getattr(exc, "code", type(exc).__name__),
                last_error=str(exc),
            )
            await self._notify("failed", str(exc), updated)

        except asyncio.CancelledError:
            log.info("Worker task cancelled for target %s (will recover on restart).", target.id)
            raise

        except Exception as exc:
            now_utc = format_utc(self._clock.now())
            updated = await asyncio.to_thread(
                repo.transition_target_status,
                self._db_path,
                target.id,
                JobStatus.FAILED,
                now_utc=now_utc,
                message=f"Unexpected worker error: {exc}",
                last_error_code="unexpected_error",
                last_error=str(exc),
            )
            await self._notify("failed", str(exc), updated)

        finally:
            done_event.set()
            lease_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await lease_task
            self._sleep_guard.release()

    async def _handle_ambiguous_commit(
        self,
        job: UploadJob,
        uploader: BaseUploader,
        error_text: str,
    ) -> None:
        now_utc = format_utc(self._clock.now())
        refreshed = await asyncio.to_thread(self.build_upload_job, job.target_id)
        if refreshed is None:
            return
        try:
            outcome = await uploader.reconcile(refreshed)
        except Exception as exc:
            updated = await asyncio.to_thread(
                repo.transition_target_status,
                self._db_path,
                job.target_id,
                JobStatus.NEEDS_REVIEW,
                now_utc=now_utc,
                message=f"{error_text}; reconcile also failed: {exc}",
                last_error_code="ambiguous_commit",
                last_error=f"{error_text}; reconcile failed: {exc}",
            )
            await self._notify("needs_review", updated.last_error or error_text, updated)
            return

        if outcome.state == ReconcileState.LIVE:
            await asyncio.to_thread(
                repo.set_target_commit_state,
                self._db_path,
                job.target_id,
                CommitState.CONFIRMED,
                now_utc=now_utc,
            )
            await asyncio.to_thread(
                repo.update_target_result,
                self._db_path,
                job.target_id,
                platform_post_id=outcome.platform_post_id,
                platform_url=outcome.platform_url,
                published_at=outcome.published_at,
                now_utc=now_utc,
            )
            if outcome.platform_post_id:
                await asyncio.to_thread(
                    repo.save_target_session,
                    self._db_path,
                    job.target_id,
                    session_uri_enc=None,
                    session_ref=outcome.platform_post_id,
                    session_expires_at=None,
                    now_utc=now_utc,
                )
            next_status = JobStatus.PUBLISHED if outcome.published_at else JobStatus.PROCESSING
            updated = await asyncio.to_thread(
                repo.transition_target_status,
                self._db_path,
                job.target_id,
                next_status,
                published_at=outcome.published_at,
                now_utc=now_utc,
                message=outcome.message or "Reconciled after ambiguous commit: post found live.",
            )
            if next_status == JobStatus.PUBLISHED:
                await asyncio.to_thread(
                    maybe_move_post_to_posted, self._db_path, job.post_id, now_utc=now_utc
                )
                await self._notify("published", f"Reconciled live on {job.platform.value}", updated)
        elif outcome.state == ReconcileState.NOT_COMMITTED:
            await asyncio.to_thread(
                repo.clear_target_session, self._db_path, job.target_id, now_utc=now_utc
            )
            await asyncio.to_thread(
                repo.transition_target_status,
                self._db_path,
                job.target_id,
                JobStatus.QUEUED,
                now_utc=now_utc,
                message="Reconciled: commit did not land; re-queued safely.",
            )
        elif outcome.state == ReconcileState.RESUMABLE and outcome.resume_offset is not None:
            await asyncio.to_thread(
                repo.set_target_commit_state,
                self._db_path,
                job.target_id,
                CommitState.NONE,
                now_utc=now_utc,
            )
            await asyncio.to_thread(
                repo.save_target_progress,
                self._db_path,
                job.target_id,
                outcome.resume_offset,
                now_utc=now_utc,
            )
            await asyncio.to_thread(
                repo.transition_target_status,
                self._db_path,
                job.target_id,
                JobStatus.QUEUED,
                now_utc=now_utc,
                message=f"Reconciled: resumable at server offset {outcome.resume_offset}.",
            )
        else:
            updated = await asyncio.to_thread(
                repo.transition_target_status,
                self._db_path,
                job.target_id,
                JobStatus.NEEDS_REVIEW,
                now_utc=now_utc,
                message=outcome.message or f"{error_text}; manual review required.",
                last_error_code="ambiguous_commit",
                last_error=outcome.message or error_text,
            )
            await self._notify("needs_review", updated.last_error or error_text, updated)

    async def _poll_processing_targets(self) -> None:
        pollable = await asyncio.to_thread(repo.list_pollable_targets, self._db_path)
        for target in pollable:
            uploader = self._uploaders.get(target.platform)
            if uploader is None:
                continue
            job = await asyncio.to_thread(self.build_upload_job, target.id)
            if job is None:
                continue
            try:
                outcome = await uploader.poll(job)
            except AuthError as exc:
                await asyncio.to_thread(
                    self._tokens.mark_reauth_required,
                    job.account_id,
                    now=self._clock.now(),
                    message=str(exc),
                )
                continue
            except Exception as exc:
                log.warning("Poll error for %s: %s", target.id, exc)
                continue

            now_utc = format_utc(self._clock.now())
            for warning in outcome.warnings:
                await asyncio.to_thread(
                    repo.append_event,
                    self._db_path,
                    target.id,
                    now_utc=now_utc,
                    message=f"WARNING ({warning.code}): {warning.message}",
                )

            if outcome.status == "published":
                pub_at = outcome.published_at or now_utc
                await asyncio.to_thread(
                    repo.update_target_result,
                    self._db_path,
                    target.id,
                    platform_post_id=outcome.platform_post_id,
                    platform_url=outcome.platform_url,
                    published_at=pub_at,
                    now_utc=now_utc,
                )
                updated = await asyncio.to_thread(
                    repo.transition_target_status,
                    self._db_path,
                    target.id,
                    JobStatus.PUBLISHED,
                    published_at=pub_at,
                    now_utc=now_utc,
                    message=outcome.message or "Published.",
                )
                await asyncio.to_thread(
                    maybe_move_post_to_posted, self._db_path, target.post_id, now_utc=now_utc
                )
                await self._notify("published", f"Published to {target.platform.value}", updated)
            elif outcome.status == "failed":
                updated = await asyncio.to_thread(
                    repo.transition_target_status,
                    self._db_path,
                    target.id,
                    JobStatus.FAILED,
                    now_utc=now_utc,
                    message=outcome.message or "Platform processing failed.",
                    last_error_code="processing_failed",
                    last_error=outcome.message or "Platform processing failed.",
                )
                await self._notify("failed", outcome.message, updated)
            elif (
                outcome.status == "paused_user_action"
                and outcome.pause_reason
                and target.status != JobStatus.PAUSED_USER_ACTION
            ):
                updated = await asyncio.to_thread(
                    repo.transition_target_status,
                    self._db_path,
                    target.id,
                    JobStatus.PAUSED_USER_ACTION,
                    pause_reason=outcome.pause_reason,
                    now_utc=now_utc,
                    message=(
                        outcome.message or f"Awaiting user action ({outcome.pause_reason})."
                    ),
                )
                await self._notify("paused_user_action", outcome.message, updated)
