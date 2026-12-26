"""Engine single-instance lock, Windows sleep prevention, and boot-time recovery."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import os
import sys
from pathlib import Path
from typing import IO

from autoposter.auth.token_store import TokenStore
from autoposter.core.models import (
    CommitState,
    JobStatus,
    Platform,
    UploadJob,
)
from autoposter.core.schedule import Clock, format_utc
from autoposter.db import repo
from autoposter.uploaders.base import BaseUploader, ReconcileState

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class EngineLockError(RuntimeError):
    """Raised when another worker process already holds data/engine.lock."""


class EngineLock:
    """OS-level advisory file lock ensuring only one worker runs at a time."""

    def __init__(self, lock_path: Path) -> None:
        self._lock_path = lock_path
        self._fh: IO[bytes] | None = None

    @property
    def held(self) -> bool:
        return self._fh is not None

    def acquire(self) -> None:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self._lock_path.open("a+b")
        try:
            fh.seek(0)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n".encode("ascii"))
            fh.flush()
            self._fh = fh
        except OSError as exc:
            fh.close()
            raise EngineLockError(
                f"Another Autoposter worker already holds '{self._lock_path}'. "
                "Stop the running instance before starting a second worker."
            ) from exc

    def release(self) -> None:
        if self._fh is None:
            return
        fh = self._fh
        self._fh = None
        with contextlib.suppress(OSError):
            fh.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            fh.close()

    def __enter__(self) -> EngineLock:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


class SleepPreventer:
    """Prevents Windows idle sleep while uploads are active (no-op on other OSes)."""

    def __init__(self) -> None:
        self._active = 0

    def acquire(self) -> None:
        self._active += 1
        if self._active == 1 and sys.platform == "win32":
            with contextlib.suppress(Exception):
                ctypes.windll.kernel32.SetThreadExecutionState(
                    ES_CONTINUOUS | ES_SYSTEM_REQUIRED
                )

    def release(self) -> None:
        if self._active <= 0:
            return
        self._active -= 1
        if self._active == 0 and sys.platform == "win32":
            with contextlib.suppress(Exception):
                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)

    def release_all(self) -> None:
        self._active = 0
        if sys.platform == "win32":
            with contextlib.suppress(Exception):
                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)


async def recover_in_flight_jobs(
    db_path: Path,
    *,
    token_store: TokenStore,
    uploaders: dict[Platform, BaseUploader],
    build_job_fn: object,
    clock: Clock,
) -> list[str]:
    """Reconcile any validating/uploading jobs left behind by a crash or restart.

    Rules:
    - If video size changed since enqueue -> fail instead of resuming corrupted bytes.
    - If commit_state == 'sent' -> reconcile via platform (never re-upload blindly).
    - If session exists with commit_state == 'none' -> ask platform for offset.
    - Otherwise -> re-queue cleanly.
    """
    from collections.abc import Callable

    builder: Callable[[str], UploadJob | None] = build_job_fn  # type: ignore[assignment]
    actions: list[str] = []
    now_utc = format_utc(clock.now())
    active = await asyncio.to_thread(repo.list_active_targets, db_path)

    for target in active:
        job = await asyncio.to_thread(builder, target.id)
        if job is None:
            continue

        # Ensure file still matches what was queued before resuming bytes.
        if not job.video_path.is_file():
            await asyncio.to_thread(
                repo.transition_target_status,
                db_path,
                target.id,
                JobStatus.FAILED,
                now_utc=now_utc,
                message=f"Video file missing during recovery: {job.video_path}",
                last_error_code="video_missing",
                last_error=f"Video file missing during recovery: {job.video_path}",
            )
            actions.append(f"{target.id}: failed (file missing)")
            continue

        actual_size = job.video_path.stat().st_size
        if actual_size != job.video_size:
            msg = (
                f"Video file size changed since enqueue ({job.video_size} -> {actual_size} bytes). "
                "Refusing to resume a modified file."
            )
            await asyncio.to_thread(
                repo.transition_target_status,
                db_path,
                target.id,
                JobStatus.FAILED,
                now_utc=now_utc,
                message=msg,
                last_error_code="video_modified",
                last_error=msg,
            )
            actions.append(f"{target.id}: failed (size changed)")
            continue

        uploader = uploaders.get(target.platform)
        has_session = bool(job.session_uri or job.session_ref)

        if target.commit_state == CommitState.SENT:
            if uploader is None:
                await asyncio.to_thread(
                    repo.transition_target_status,
                    db_path,
                    target.id,
                    JobStatus.NEEDS_REVIEW,
                    now_utc=now_utc,
                    message=(
                        "Commit was sent before crash and no adapter is loaded; check platform."
                    ),
                    last_error_code="no_adapter",
                    last_error="No uploader adapter available for reconciliation.",
                )
                actions.append(f"{target.id}: needs_review (no adapter)")
                continue

            try:
                outcome = await uploader.reconcile(job)
            except Exception as exc:
                msg = f"Reconciliation failed after commit_state=sent: {exc}"
                await asyncio.to_thread(
                    repo.transition_target_status,
                    db_path,
                    target.id,
                    JobStatus.NEEDS_REVIEW,
                    now_utc=now_utc,
                    message=msg,
                    last_error_code="reconcile_failed",
                    last_error=msg,
                )
                actions.append(f"{target.id}: needs_review (reconcile error)")
                continue

            if outcome.state == ReconcileState.LIVE:
                await asyncio.to_thread(
                    repo.set_target_commit_state,
                    db_path,
                    target.id,
                    CommitState.CONFIRMED,
                    now_utc=now_utc,
                )
                if outcome.platform_post_id:
                    await asyncio.to_thread(
                        repo.save_target_session,
                        db_path,
                        target.id,
                        session_uri_enc=None,
                        session_ref=outcome.platform_post_id,
                        session_expires_at=None,
                        now_utc=now_utc,
                    )
                await asyncio.to_thread(
                    repo.update_target_result,
                    db_path,
                    target.id,
                    platform_post_id=outcome.platform_post_id,
                    platform_url=outcome.platform_url,
                    published_at=outcome.published_at,
                    now_utc=now_utc,
                )
                next_status = JobStatus.PUBLISHED if outcome.published_at else JobStatus.PROCESSING
                await asyncio.to_thread(
                    repo.transition_target_status,
                    db_path,
                    target.id,
                    next_status,
                    now_utc=now_utc,
                    published_at=outcome.published_at,
                    message=outcome.message or "Reconciled after crash: post found live.",
                )
                actions.append(f"{target.id}: {next_status.value} (reconciled live)")
            elif outcome.state == ReconcileState.RESUMABLE and outcome.resume_offset is not None:
                await asyncio.to_thread(
                    repo.set_target_commit_state,
                    db_path,
                    target.id,
                    CommitState.NONE,
                    now_utc=now_utc,
                )
                await asyncio.to_thread(
                    repo.save_target_progress,
                    db_path,
                    target.id,
                    outcome.resume_offset,
                    now_utc=now_utc,
                )
                await asyncio.to_thread(
                    repo.transition_target_status,
                    db_path,
                    target.id,
                    JobStatus.QUEUED,
                    now_utc=now_utc,
                    message=(
                        f"Reconciled resumable upload at server offset {outcome.resume_offset}."
                    ),
                )
                actions.append(f"{target.id}: queued (resume @{outcome.resume_offset})")
            elif outcome.state == ReconcileState.NOT_COMMITTED:
                await asyncio.to_thread(
                    repo.clear_target_session, db_path, target.id, now_utc=now_utc
                )
                await asyncio.to_thread(
                    repo.transition_target_status,
                    db_path,
                    target.id,
                    JobStatus.QUEUED,
                    now_utc=now_utc,
                    message="Reconciled: commit did not land; re-queued safely.",
                )
                actions.append(f"{target.id}: queued (not committed)")
            else:
                await asyncio.to_thread(
                    repo.transition_target_status,
                    db_path,
                    target.id,
                    JobStatus.NEEDS_REVIEW,
                    now_utc=now_utc,
                    message=outcome.message
                    or "Uncertain whether post was published; please check platform manually.",
                    last_error_code="ambiguous_commit",
                    last_error=outcome.message or "Ambiguous commit state after crash.",
                )
                actions.append(f"{target.id}: needs_review (unknown)")
            continue

        if has_session and uploader is not None:
            try:
                outcome = await uploader.reconcile(job)
            except Exception:
                await asyncio.to_thread(
                    repo.transition_target_status,
                    db_path,
                    target.id,
                    JobStatus.QUEUED,
                    now_utc=now_utc,
                    message="Session check failed on boot (commit not sent); will retry cleanly.",
                )
                actions.append(f"{target.id}: queued (reconcile fallback)")
                continue

            if outcome.state == ReconcileState.RESUMABLE and outcome.resume_offset is not None:
                await asyncio.to_thread(
                    repo.save_target_progress,
                    db_path,
                    target.id,
                    outcome.resume_offset,
                    now_utc=now_utc,
                )
                await asyncio.to_thread(
                    repo.transition_target_status,
                    db_path,
                    target.id,
                    JobStatus.QUEUED,
                    now_utc=now_utc,
                    message=(
                        f"Resuming interrupted upload from server offset {outcome.resume_offset}."
                    ),
                )
                actions.append(f"{target.id}: queued (resume @{outcome.resume_offset})")
            elif outcome.state == ReconcileState.LIVE:
                await asyncio.to_thread(
                    repo.set_target_commit_state,
                    db_path,
                    target.id,
                    CommitState.CONFIRMED,
                    now_utc=now_utc,
                )
                if outcome.platform_post_id:
                    await asyncio.to_thread(
                        repo.save_target_session,
                        db_path,
                        target.id,
                        session_uri_enc=None,
                        session_ref=outcome.platform_post_id,
                        session_expires_at=None,
                        now_utc=now_utc,
                    )
                await asyncio.to_thread(
                    repo.update_target_result,
                    db_path,
                    target.id,
                    platform_post_id=outcome.platform_post_id,
                    platform_url=outcome.platform_url,
                    published_at=outcome.published_at,
                    now_utc=now_utc,
                )
                next_status = JobStatus.PUBLISHED if outcome.published_at else JobStatus.PROCESSING
                await asyncio.to_thread(
                    repo.transition_target_status,
                    db_path,
                    target.id,
                    next_status,
                    now_utc=now_utc,
                    published_at=outcome.published_at,
                    message=outcome.message or "Reconciled: video already uploaded.",
                )
                actions.append(f"{target.id}: {next_status.value} (already live)")
            else:
                await asyncio.to_thread(
                    repo.clear_target_session, db_path, target.id, now_utc=now_utc
                )
                await asyncio.to_thread(
                    repo.transition_target_status,
                    db_path,
                    target.id,
                    JobStatus.QUEUED,
                    now_utc=now_utc,
                    message="Previous session expired before commit; cleared and re-queued.",
                )
                actions.append(f"{target.id}: queued (session reset)")
            continue

        await asyncio.to_thread(
            repo.transition_target_status,
            db_path,
            target.id,
            JobStatus.QUEUED,
            now_utc=now_utc,
            message="Recovered interrupted job with no active session; re-queued.",
        )
        actions.append(f"{target.id}: queued (no session)")

    return actions
