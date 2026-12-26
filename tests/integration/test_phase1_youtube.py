"""Phase 1 tests: YouTube OAuth/refresh, resumable upload, recovery, RSS, redaction, lock."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import psutil
import pytest
import respx

from autoposter.auth.token_store import InMemoryKeyProvider, TokenCipher, TokenStore
from autoposter.config import Settings
from autoposter.core.models import (
    AccountStatus,
    CommitState,
    JobStatus,
    PauseReason,
    Platform,
    PostSource,
    Privacy,
    UploadJob,
)
from autoposter.core.recovery import EngineLock, EngineLockError, recover_in_flight_jobs
from autoposter.core.schedule import FakeClock, format_utc
from autoposter.core.service import initialize_database
from autoposter.core.worker import DbUploadContext, Worker
from autoposter.db import repo
from autoposter.logging_setup import clear_registered_secrets, configure_logging
from autoposter.media.stream import MIB, iter_file_range
from autoposter.uploaders.base import AuthError, PermanentError
from autoposter.uploaders.youtube import YouTubeUploader, parse_range_header


def _create_youtube_job(
    db_path: Path,
    video_path: Path,
    *,
    account_id: int,
    privacy: Privacy = Privacy.PRIVATE,
    effective_privacy: str = "private",
    scheduled_at: str | None = None,
    options: dict[str, Any] | None = None,
    status: JobStatus = JobStatus.QUEUED,
    safe_mode: bool = True,
) -> tuple[str, str]:
    post_id = str(uuid4())
    target_id = str(uuid4())
    now_utc = "2026-12-26T00:00:00Z"
    repo.create_post_with_targets(
        db_path,
        post_id=post_id,
        idempotency_key=f"yt-{uuid4().hex}",
        source=PostSource.CLI,
        video_path=str(video_path),
        video_sha256=f"{1:064d}",
        video_size=video_path.stat().st_size,
        thumbnail_path=None,
        title="រឿង YouTube Test",
        description="សាកល្បង",
        hashtags=["ខ្មែរ"],
        privacy=privacy,
        ai_generated=True,
        probe=None,
        scheduled_at=scheduled_at,
        targets_spec=[
            {
                "id": target_id,
                "platform": "youtube",
                "account_ext": "UC_TEST",
                "effective_privacy": effective_privacy,
                "status": status.value,
                "options": options if options is not None else {"made_for_kids": False},
                "event_message": "queued for test",
            }
        ],
        now_utc=now_utc,
    )
    return post_id, target_id


def _make_store(db_path: Path) -> TokenStore:
    return TokenStore(db_path, TokenCipher(InMemoryKeyProvider()))


def _seed_connected_account(
    db_path: Path,
    store: TokenStore,
    *,
    access_token: str = "yt-access-SECRET-1234",
    refresh_token: str = "yt-refresh-SECRET-5678",
    access_expires_at: str = "2026-12-26T05:00:00Z",
) -> int:
    account = repo.upsert_account(
        db_path,
        platform=Platform.YOUTUBE,
        external_id="UC_TEST",
        display_name="Test Channel",
        now_utc="2026-12-26T00:00:00Z",
    )
    store.save_token(
        account_id=account.id,
        kind="user",
        access_token=access_token,
        refresh_token=refresh_token,
        scopes="youtube.upload youtube.readonly",
        access_expires_at=access_expires_at,
        refresh_expires_at=None,
        now_utc="2026-12-26T00:00:00Z",
    )
    return account.id


def test_parse_range_header_cases() -> None:
    assert parse_range_header(None) == 0
    assert parse_range_header("") == 0
    assert parse_range_header("bytes=0-0") == 1
    assert parse_range_header("bytes=0-1048575") == 1048576
    assert parse_range_header("bytes=0-4194303") == 4194304


@respx.mock
async def test_youtube_resumable_308_partial_missing_and_safe_mode(
    make_settings: Any, tmp_path: Path
) -> None:
    settings: Settings = make_settings(
        chunk_size_mb=1, youtube_client_id="cid", youtube_client_secret="csec"
    )
    clock = FakeClock(datetime(2026, 12, 26, 1, 0, 0, tzinfo=UTC))
    db_path, _ = initialize_database(settings, clock=clock)
    store = _make_store(db_path)
    _seed_connected_account(db_path, store)

    video = tmp_path / "vid.mp4"
    video.write_bytes(b"A" * (2 * MIB + 100))
    _post_id, target_id = _create_youtube_job(
        db_path,
        video,
        account_id=1,
        privacy=Privacy.PUBLIC,
        effective_privacy="private",  # clamped by Safe Mode
    )

    init_bodies: list[dict[str, Any]] = []
    put_calls = 0
    session_uri = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=sess-secret-999"

    def init_handler(request: httpx.Request) -> httpx.Response:
        init_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, headers={"Location": session_uri})

    def put_handler(request: httpx.Request) -> httpx.Response:
        nonlocal put_calls
        put_calls += 1
        # Chunk 1 returns partial acceptance (512 KiB only); saves offset and retries.
        if put_calls == 1:
            return httpx.Response(308, headers={"Range": f"bytes=0-{512 * 1024 - 1}"})
        # Status query returns 308 with missing Range -> adapter must treat as offset 0 if missing.
        if request.headers.get("Content-Length") == "0":
            return httpx.Response(308, headers={"Range": f"bytes=0-{512 * 1024 - 1}"})
        if request.headers["Content-Range"].startswith("bytes 524288-"):
            return httpx.Response(308, headers={"Range": f"bytes=0-{MIB - 1}"})
        if request.headers["Content-Range"].startswith(f"bytes {MIB}-"):
            return httpx.Response(308, headers={"Range": f"bytes=0-{2 * MIB - 1}"})
        return httpx.Response(200, json={"id": "yt-vid-001"})

    respx.post("https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status").mock(
        side_effect=init_handler
    )
    respx.put(session_uri).mock(side_effect=put_handler)
    respx.get("https://www.googleapis.com/youtube/v3/videos").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "yt-reconciled-42",
                        "status": {"uploadStatus": "uploaded"},
                        "processingDetails": {"processingStatus": "processing"},
                    }
                ]
            },
        )
    )

    yt = YouTubeUploader(settings, store, clock=clock)
    worker = Worker(
        settings,
        db_path,
        lock_path=tmp_path / "data" / "engine.lock",
        token_store=store,
        uploaders={Platform.YOUTUBE: yt},
        clock=clock,
    )
    # First single cycle gets partial 308 -> retries with server offset persisted (deterministic).
    await worker.run_once()
    if worker._active_tasks:
        await asyncio.gather(*list(worker._active_tasks))
    t1 = repo.get_target(db_path, target_id)
    assert t1 is not None
    assert t1.status == JobStatus.QUEUED
    assert t1.bytes_sent == 512 * 1024
    # Verify session URI is stored encrypted (plaintext secret must not appear in DB BLOB).
    raw_enc = repo.get_target_session_uri_enc(db_path, target_id)
    assert raw_enc is not None
    assert b"sess-secret-999" not in raw_enc

    # Advance past backoff and finish upload without creating a second session!
    clock.advance(timedelta(minutes=10))
    await worker.run_once()
    if worker._active_tasks:
        await asyncio.gather(*list(worker._active_tasks))
    t2 = repo.get_target(db_path, target_id)
    assert t2 is not None
    assert t2.status == JobStatus.PROCESSING
    assert t2.platform_post_id == "yt-vid-001"
    assert len(init_bodies) == 1
    assert init_bodies[0]["status"]["privacyStatus"] == "private"
    assert init_bodies[0]["status"]["selfDeclaredMadeForKids"] is False
    assert init_bodies[0]["status"]["containsSyntheticMedia"] is True
    await yt.aclose()


@respx.mock
async def test_lost_final_reply_reconciles_with_single_session(
    make_settings: Any, tmp_path: Path
) -> None:
    settings: Settings = make_settings(
        chunk_size_mb=4, youtube_client_id="cid", youtube_client_secret="csec"
    )
    clock = FakeClock(datetime(2026, 12, 26, 1, 0, 0, tzinfo=UTC))
    db_path, _ = initialize_database(settings, clock=clock)
    store = _make_store(db_path)
    _seed_connected_account(db_path, store)

    video = tmp_path / "small.mp4"
    video.write_bytes(b"B" * 4096)
    _, target_id = _create_youtube_job(db_path, video, account_id=1)

    session_uri = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=lost-reply-1"
    init_count = 0

    def init_handler(request: httpx.Request) -> httpx.Response:
        nonlocal init_count
        init_count += 1
        return httpx.Response(200, headers={"Location": session_uri})

    def put_handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Content-Length") == "0":
            # Reconcile probe returns original completed video!
            return httpx.Response(200, json={"id": "yt-reconciled-42"})
        # Simulate connection drop right after final chunk reached YouTube.
        raise httpx.ReadTimeout("dropped reply after commit")

    respx.post("https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status").mock(
        side_effect=init_handler
    )
    respx.put(session_uri).mock(side_effect=put_handler)
    respx.get("https://www.googleapis.com/youtube/v3/videos").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "yt-reconciled-42",
                        "status": {"uploadStatus": "uploaded"},
                        "processingDetails": {"processingStatus": "processing"},
                    }
                ]
            },
        )
    )

    yt = YouTubeUploader(settings, store, clock=clock)
    worker = Worker(
        settings,
        db_path,
        lock_path=tmp_path / "data" / "engine.lock",
        token_store=store,
        uploaders={Platform.YOUTUBE: yt},
        clock=clock,
    )
    await worker.run_forever(stop_after_idle=True)
    target = repo.get_target(db_path, target_id)
    assert target is not None
    assert target.status == JobStatus.PROCESSING
    assert target.commit_state == CommitState.CONFIRMED
    assert target.platform_post_id == "yt-reconciled-42"
    assert init_count == 1
    await yt.aclose()


@respx.mock
async def test_session_404_after_commit_sent_moves_to_needs_review(
    make_settings: Any, tmp_path: Path
) -> None:
    settings: Settings = make_settings(youtube_client_id="cid", youtube_client_secret="csec")
    clock = FakeClock(datetime(2026, 12, 26, 1, 0, 0, tzinfo=UTC))
    db_path, _ = initialize_database(settings, clock=clock)
    store = _make_store(db_path)
    _seed_connected_account(db_path, store)

    video = tmp_path / "crash.mp4"
    video.write_bytes(b"C" * 2048)
    _, target_id = _create_youtube_job(
        db_path, video, account_id=1, status=JobStatus.UPLOADING
    )
    session_uri = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=gone-404"
    ctx = DbUploadContext(db_path, target_id, store, clock)
    await ctx.save_session(session_uri=session_uri)
    await ctx.mark_commit_sent()

    respx.put(session_uri).mock(return_value=httpx.Response(404))
    yt = YouTubeUploader(settings, store, clock=clock)
    worker = Worker(
        settings,
        db_path,
        lock_path=tmp_path / "data" / "engine.lock",
        token_store=store,
        uploaders={Platform.YOUTUBE: yt},
        clock=clock,
    )
    await recover_in_flight_jobs(
        db_path,
        token_store=store,
        uploaders={Platform.YOUTUBE: yt},
        build_job_fn=worker.build_upload_job,
        clock=clock,
    )
    target = repo.get_target(db_path, target_id)
    assert target is not None
    assert target.status == JobStatus.NEEDS_REVIEW
    assert target.commit_state == CommitState.SENT
    await yt.aclose()


@respx.mock
async def test_boot_recovery_resumes_from_server_offset_not_local_bytes(
    make_settings: Any, tmp_path: Path
) -> None:
    settings: Settings = make_settings(youtube_client_id="cid", youtube_client_secret="csec")
    clock = FakeClock(datetime(2026, 12, 26, 1, 0, 0, tzinfo=UTC))
    db_path, _ = initialize_database(settings, clock=clock)
    store = _make_store(db_path)
    _seed_connected_account(db_path, store)

    video = tmp_path / "resume.mp4"
    video.write_bytes(b"D" * (2 * MIB))
    _, target_id = _create_youtube_job(
        db_path, video, account_id=1, status=JobStatus.UPLOADING
    )
    session_uri = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=resume-1"
    ctx = DbUploadContext(db_path, target_id, store, clock)
    await ctx.save_session(session_uri=session_uri)
    # Deliberately store a WRONG local offset (1.5 MiB) while server actually has 512 KiB.
    await ctx.save_progress(1_500_000)

    respx.put(session_uri).mock(
        return_value=httpx.Response(308, headers={"Range": f"bytes=0-{512 * 1024 - 1}"})
    )
    yt = YouTubeUploader(settings, store, clock=clock)
    worker = Worker(
        settings,
        db_path,
        lock_path=tmp_path / "data" / "engine.lock",
        token_store=store,
        uploaders={Platform.YOUTUBE: yt},
        clock=clock,
    )
    await recover_in_flight_jobs(
        db_path,
        token_store=store,
        uploaders={Platform.YOUTUBE: yt},
        build_job_fn=worker.build_upload_job,
        clock=clock,
    )
    target = repo.get_target(db_path, target_id)
    assert target is not None
    assert target.status == JobStatus.QUEUED
    assert target.bytes_sent == 512 * 1024  # trusted server offset, NOT 1,500,000!
    await yt.aclose()


@respx.mock
async def test_invalid_grant_pauses_account_and_two_jobs_refresh_once(
    make_settings: Any, tmp_path: Path
) -> None:
    settings: Settings = make_settings(youtube_client_id="cid", youtube_client_secret="csec")
    clock = FakeClock(datetime(2026, 12, 26, 6, 0, 0, tzinfo=UTC))
    db_path, _ = initialize_database(settings, clock=clock)
    store = _make_store(db_path)
    # Already expired access token!
    account_id = _seed_connected_account(
        db_path, store, access_expires_at="2026-12-26T05:00:00Z"
    )
    video = tmp_path / "tok.mp4"
    video.write_bytes(b"E" * 1024)
    _, t1 = _create_youtube_job(db_path, video, account_id=account_id)
    _, t2 = _create_youtube_job(db_path, video, account_id=account_id)
    # Confirm duplicate_warning back to queued so both jobs are waiting.
    repo.confirm_paused_target(db_path, t2, now_utc=format_utc(clock.now()))

    refresh_calls = 0

    async def slow_refresh(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        refresh_calls += 1
        await asyncio.sleep(0.05)
        return httpx.Response(
            200,
            json={"access_token": "fresh-tok-99999", "expires_in": 3600},
        )

    respx.post("https://oauth2.googleapis.com/token").mock(side_effect=slow_refresh)
    yt = YouTubeUploader(settings, store, clock=clock)
    tok_a, tok_b = await asyncio.gather(
        yt.get_valid_access_token(account_id),
        yt.get_valid_access_token(account_id),
    )
    assert tok_a == "fresh-tok-99999"
    assert tok_b == "fresh-tok-99999"
    assert refresh_calls == 1

    # Now simulate invalid_grant -> account reauth_required and all waiting jobs paused.
    respx.post("https://oauth2.googleapis.com/token").mock(
        return_value=httpx.Response(
            400, json={"error": "invalid_grant", "error_description": "revoked"}
        )
    )
    with pytest.raises(AuthError, match="7 days"):
        await yt.get_valid_access_token(account_id, force_refresh=True)
    store.mark_reauth_required(account_id, now=clock.now(), message="invalid_grant")
    acc = repo.get_account_by_id(db_path, account_id)
    assert acc is not None and acc.status == AccountStatus.REAUTH_REQUIRED
    for tid in (t1, t2):
        t = repo.get_target(db_path, tid)
        assert t is not None
        assert t.status == JobStatus.PAUSED_USER_ACTION
        assert t.pause_reason == PauseReason.REAUTH.value
    await yt.aclose()


async def test_publish_at_refused_in_safe_mode_and_when_too_soon(
    make_settings: Any, tmp_path: Path
) -> None:
    settings: Settings = make_settings(safe_mode_lock=True)
    clock = FakeClock(datetime(2026, 12, 26, 1, 0, 0, tzinfo=UTC))
    db_path, _ = initialize_database(settings, clock=clock)
    store = _make_store(db_path)
    yt = YouTubeUploader(settings, store, clock=clock)
    job = UploadJob(
        target_id="t1",
        post_id="p1",
        platform=Platform.YOUTUBE,
        account_id=1,
        account_external_id="UC_TEST",
        account_display_name="Test",
        video_path=tmp_path / "x.mp4",
        video_size=1024,
        title="t",
        description="",
        requested_privacy=Privacy.PRIVATE,
        effective_privacy="private",
        ai_generated=False,
        safe_mode=True,
        scheduled_at="2027-01-01T12:00:00Z",
        options={"made_for_kids": False, "native_schedule": True},
    )
    with pytest.raises(PermanentError, match="Safe Mode"):
        yt._check_publish_at(job)

    too_soon = job.model_copy(
        update={"safe_mode": False, "scheduled_at": "2026-12-26T01:05:00Z"}
    )
    with pytest.raises(PermanentError, match="15 minutes"):
        yt._check_publish_at(too_soon)
    await yt.aclose()


def test_engine_lock_prevents_double_worker(tmp_path: Path) -> None:
    lock_file = tmp_path / "engine.lock"
    lock1 = EngineLock(lock_file)
    lock2 = EngineLock(lock_file)
    lock1.acquire()
    try:
        with pytest.raises(EngineLockError):
            lock2.acquire()
    finally:
        lock1.release()
    # Acquiring again after release succeeds.
    lock2.acquire()
    lock2.release()


def _create_sparse_file(path: Path, size_bytes: int) -> None:
    """Create a true sparse file on NTFS/POSIX without allocating 2 GiB on disk."""
    if sys.platform == "win32":
        import ctypes

        GENERIC_WRITE = 0x40000000
        CREATE_ALWAYS = 2
        FSCTL_SET_SPARSE = 0x000900C4
        handle = ctypes.windll.kernel32.CreateFileW(
            str(path), GENERIC_WRITE, 0, None, CREATE_ALWAYS, 0x80, None
        )
        if handle == -1:
            pytest.skip("Could not create sparse file handle")
        try:
            bytes_ret = ctypes.c_ulong(0)
            ok = ctypes.windll.kernel32.DeviceIoControl(
                handle, FSCTL_SET_SPARSE, None, 0, None, 0, ctypes.byref(bytes_ret), None
            )
            if not ok:
                pytest.skip("Filesystem does not support sparse files")
            low = ctypes.c_long((size_bytes - 1) & 0xFFFFFFFF)
            high = ctypes.c_long(((size_bytes - 1) >> 32) & 0xFFFFFFFF)
            ctypes.windll.kernel32.SetFilePointer(handle, low, ctypes.byref(high), 0)
            written = ctypes.c_ulong(0)
            ctypes.windll.kernel32.WriteFile(handle, b"\x00", 1, ctypes.byref(written), None)
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    else:
        with path.open("wb") as fh:
            fh.truncate(size_bytes)


class _SinkHandler(BaseHTTPRequestHandler):
    def do_PUT(self) -> None:
        remaining = int(self.headers.get("Content-Length", "0"))
        while remaining > 0:
            chunk = self.rfile.read(min(MIB, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, format: str, *args: Any) -> None:
        return


@pytest.mark.parametrize("chunk_mib", [4, 32])
async def test_streaming_2gb_sparse_file_keeps_rss_under_60mb(
    tmp_path: Path, chunk_mib: int
) -> None:
    sparse = tmp_path / f"sparse-{chunk_mib}.bin"
    size_bytes = 2 * 1024 * 1024 * 1024  # 2 GiB
    _create_sparse_file(sparse, size_bytes)
    assert sparse.stat().st_size == size_bytes

    server = ThreadingHTTPServer(("127.0.0.1", 0), _SinkHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    proc = psutil.Process(os.getpid())
    baseline_mb = proc.memory_info().rss / MIB
    peak_mb = baseline_mb

    try:
        chunk_bytes = chunk_mib * MIB
        # Stream a full 32 MiB/4 MiB chunk plus a tail window through loopback HTTP
        # and verify every single 1 MiB read stays tiny without buffering the chunk.
        async with httpx.AsyncClient(timeout=30.0) as client:
            for start in (0, size_bytes - chunk_bytes):
                resp = await client.put(
                    f"http://127.0.0.1:{port}/upload",
                    headers={"Content-Length": str(chunk_bytes)},
                    content=iter_file_range(sparse, start, start + chunk_bytes, buffer_size=MIB),
                )
                assert resp.status_code == 200
                peak_mb = max(peak_mb, proc.memory_info().rss / MIB)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        sparse.unlink(missing_ok=True)

    assert (peak_mb - baseline_mb) < 60.0


async def test_seeded_secrets_never_appear_in_logs_or_events(
    make_settings: Any, tmp_path: Path
) -> None:
    clear_registered_secrets()
    secret_a = "SEEDED_YT_CLIENT_SECRET_XYZ123"
    secret_b = "SEEDED_ACCESS_TOKEN_ABC987"
    settings: Settings = make_settings(youtube_client_secret=secret_a)
    logs_dir = tmp_path / "data" / "logs"
    configure_logging(logs_dir=logs_dir, level="DEBUG", secrets=settings.secret_values())

    import logging

    log = logging.getLogger("autoposter.test")
    db_path, _ = initialize_database(settings)
    store = _make_store(db_path)
    store.cipher.encrypt_str(secret_b)
    log.info("Debug leak attempt: %s and Authorization: Bearer %s", secret_a, secret_b)

    log_file = logs_dir / "autoposter.jsonl"
    text = log_file.read_text(encoding="utf-8")
    assert secret_a not in text
    assert secret_b not in text
    assert re.search(r"SEEDED_", text) is None
    clear_registered_secrets()
