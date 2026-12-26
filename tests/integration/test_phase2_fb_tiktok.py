"""Phase 2 tests: Facebook Pages, TikTok, 3-target isolation, token rotation, missed policies."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import respx

from autoposter.auth.oauth import pkce_challenge_tiktok_hex
from autoposter.auth.token_store import InMemoryKeyProvider, TokenCipher, TokenStore
from autoposter.config import MissedPolicy, Settings
from autoposter.core.models import (
    CommitState,
    JobStatus,
    PauseReason,
    Platform,
    PostSource,
    Privacy,
)
from autoposter.core.schedule import FakeClock, format_utc
from autoposter.core.service import initialize_database
from autoposter.core.worker import DbUploadContext, Worker, apply_missed_schedule_policy
from autoposter.db import repo
from autoposter.uploaders.base import QuotaError, ReconcileState
from autoposter.uploaders.facebook import FacebookUploader, extract_bytes_transferred
from autoposter.uploaders.tiktok import TikTokUploader
from autoposter.uploaders.youtube import YouTubeUploader


def _store(db_path: Path) -> TokenStore:
    return TokenStore(db_path, TokenCipher(InMemoryKeyProvider()))


def _seed_all_three_accounts(db_path: Path, store: TokenStore) -> dict[Platform, int]:
    now_utc = "2026-12-26T00:00:00Z"
    yt = repo.upsert_account(
        db_path, platform=Platform.YOUTUBE, external_id="UC_1", display_name="YT", now_utc=now_utc
    )
    store.save_token(
        account_id=yt.id,
        kind="user",
        access_token="yt-acc-tok",
        refresh_token="yt-ref-tok",
        scopes="youtube.upload youtube.readonly",
        access_expires_at="2026-12-27T00:00:00Z",
        refresh_expires_at=None,
        now_utc=now_utc,
    )
    fb = repo.upsert_account(
        db_path,
        platform=Platform.FACEBOOK,
        external_id="PAGE_1",
        display_name="FB",
        now_utc=now_utc,
    )
    store.save_token(
        account_id=fb.id,
        kind="user",
        access_token="fb-user-tok",
        refresh_token=None,
        scopes="pages_show_list pages_read_engagement pages_manage_posts",
        access_expires_at="2027-02-01T00:00:00Z",
        refresh_expires_at=None,
        now_utc=now_utc,
    )
    store.save_token(
        account_id=fb.id,
        kind="page",
        access_token="fb-page-tok",
        refresh_token=None,
        scopes="pages_show_list pages_read_engagement pages_manage_posts",
        access_expires_at=None,
        refresh_expires_at=None,
        now_utc=now_utc,
    )
    tt = repo.upsert_account(
        db_path, platform=Platform.TIKTOK, external_id="TT_1", display_name="TT", now_utc=now_utc
    )
    store.save_token(
        account_id=tt.id,
        kind="user",
        access_token="tt-acc-tok",
        refresh_token="tt-ref-old",
        scopes="user.info.basic video.upload",
        access_expires_at="2026-12-27T00:00:00Z",
        refresh_expires_at="2027-12-26T00:00:00Z",
        now_utc=now_utc,
    )
    return {Platform.YOUTUBE: yt.id, Platform.FACEBOOK: fb.id, Platform.TIKTOK: tt.id}


def test_tiktok_hex_pkce_fixed_vector() -> None:
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    expected_hex = hashlib.sha256(verifier.encode("ascii")).hexdigest()
    assert pkce_challenge_tiktok_hex(verifier) == expected_hex
    # Must NOT be base64url (always 64 lowercase hex chars).
    assert len(expected_hex) == 64
    assert all(ch in "0123456789abcdef" for ch in expected_hex)


def test_facebook_bytes_transferred_spelling_tolerance() -> None:
    assert extract_bytes_transferred({"bytes_transfered": 1234}) == 1234
    assert extract_bytes_transferred({"bytes_transferred": 5678}) == 5678
    assert extract_bytes_transferred({}) == 0


@respx.mock
async def test_three_targets_facebook_fails_others_still_finish(
    make_settings: Any, tmp_path: Path
) -> None:
    settings: Settings = make_settings(
        meta_graph_version="v27.0",
        meta_app_id="12345",
        meta_app_secret="meta-secret",
        youtube_client_id="cid",
        youtube_client_secret="csec",
        tiktok_client_key="tk",
        tiktok_client_secret="ts",
        chunk_size_mb=6,
    )
    clock = FakeClock(datetime(2026, 12, 26, 2, 0, 0, tzinfo=UTC))
    db_path, _ = initialize_database(settings, clock=clock)
    store = _store(db_path)
    _seed_all_three_accounts(db_path, store)

    video = tmp_path / "multi.mp4"
    video.write_bytes(b"M" * 4096)
    post_id = str(uuid4())
    t_yt, t_fb, t_tt = str(uuid4()), str(uuid4()), str(uuid4())
    repo.create_post_with_targets(
        db_path,
        post_id=post_id,
        idempotency_key="multi-0001",
        source=PostSource.CLI,
        video_path=str(video),
        video_sha256=f"{2:064d}",
        video_size=4096,
        thumbnail_path=None,
        title="Multi Khmer រឿង ១",
        description="desc",
        hashtags=["ខ្មែរ"],
        privacy=Privacy.PUBLIC,
        ai_generated=True,
        probe=None,
        scheduled_at=None,
        targets_spec=[
            {
                "id": t_yt,
                "platform": "youtube",
                "account_ext": "UC_1",
                "effective_privacy": "private",
                "status": "queued",
                "options": {"made_for_kids": False},
                "event_message": "queued",
            },
            {
                "id": t_fb,
                "platform": "facebook",
                "account_ext": "PAGE_1",
                "effective_privacy": "DRAFT",
                "status": "queued",
                "options": {"mode": "reel"},
                "event_message": "queued",
            },
            {
                "id": t_tt,
                "platform": "tiktok",
                "account_ext": "TT_1",
                "effective_privacy": "inbox",
                "status": "queued",
                "options": {"mode": "draft", "caption": "ភាគ ១ 🌾 #ខ្មែរ"},
                "event_message": "queued",
            },
        ],
        now_utc=format_utc(clock.now()),
    )

    # YouTube succeeds
    yt_sess = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=m-yt"
    respx.post(
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
    ).mock(return_value=httpx.Response(200, headers={"Location": yt_sess}))
    respx.put(yt_sess).mock(return_value=httpx.Response(200, json={"id": "yt-m-1"}))
    respx.get("https://www.googleapis.com/youtube/v3/videos").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {"id": "yt-m-1", "processingDetails": {"processingStatus": "succeeded"}}
                ]
            },
        )
    )

    # Facebook fails permanently
    respx.post("https://graph.facebook.com/v27.0/PAGE_1/video_reels").mock(
        return_value=httpx.Response(400, json={"error": {"code": 100, "message": "bad reel"}})
    )

    # TikTok draft delivers to inbox, then poll sees PUBLISH_COMPLETE
    tt_upload_url = "https://open-upload.tiktokapis.com/video/m-tt"
    respx.post("https://open.tiktokapis.com/v2/post/publish/inbox/video/init/").mock(
        return_value=httpx.Response(
            200,
            json={
                "error": {"code": "ok"},
                "data": {"publish_id": "pub-tt-1", "upload_url": tt_upload_url},
            },
        )
    )
    respx.put(tt_upload_url).mock(return_value=httpx.Response(201))
    tt_poll_count = 0

    def tt_status_handler(request: httpx.Request) -> httpx.Response:
        nonlocal tt_poll_count
        tt_poll_count += 1
        state = "SEND_TO_USER_INBOX" if tt_poll_count == 1 else "PUBLISH_COMPLETE"
        return httpx.Response(
            200,
            json={
                "error": {"code": "ok"},
                "data": {"status": state, "publicaly_available_post_id": ["777888"]},
            },
        )

    respx.post("https://open.tiktokapis.com/v2/post/publish/status/fetch/").mock(
        side_effect=tt_status_handler
    )

    yt = YouTubeUploader(settings, store, clock=clock)
    fb = FacebookUploader(settings, store, clock=clock)
    tt = TikTokUploader(settings, store, clock=clock)
    worker = Worker(
        settings,
        db_path,
        lock_path=tmp_path / "data" / "engine.lock",
        token_store=store,
        uploaders={Platform.YOUTUBE: yt, Platform.FACEBOOK: fb, Platform.TIKTOK: tt},
        clock=clock,
    )
    # Run deterministic cycles awaiting active uploads between polls.
    await worker.run_once()
    if worker._active_tasks:
        await asyncio.gather(*list(worker._active_tasks))
    assert repo.get_target(db_path, t_tt).status == JobStatus.PAUSED_USER_ACTION  # type: ignore[union-attr]
    await worker.run_once()  # TikTok poll #1: SEND_TO_USER_INBOX
    await worker.run_once()  # TikTok poll #2: PUBLISH_COMPLETE

    assert repo.get_target(db_path, t_fb) is not None
    assert repo.get_target(db_path, t_fb).status == JobStatus.FAILED  # type: ignore[union-attr]
    assert repo.get_target(db_path, t_yt).status == JobStatus.PUBLISHED  # type: ignore[union-attr]
    tt_final = repo.get_target(db_path, t_tt)
    assert tt_final is not None
    assert tt_final.options["caption"] == "ភាគ ១ 🌾 #ខ្មែរ"
    assert tt_final.status == JobStatus.PUBLISHED

    await yt.aclose()
    await fb.aclose()
    await tt.aclose()


@respx.mock
async def test_facebook_resume_lost_finish_and_video_unknown_review(
    make_settings: Any, tmp_path: Path
) -> None:
    settings: Settings = make_settings(
        meta_graph_version="v27.0",
        meta_app_id="12345",
        meta_app_secret="sec",
        safe_mode_lock=True,
    )
    clock = FakeClock(datetime(2026, 12, 26, 2, 0, 0, tzinfo=UTC))
    db_path, _ = initialize_database(settings, clock=clock)
    store = _store(db_path)
    ids = _seed_all_three_accounts(db_path, store)
    video = tmp_path / "reel.mp4"
    video.write_bytes(b"R" * 1000)

    # 1. Resume from bytes_transfered and reconcile lost finish reply.
    t_reel = str(uuid4())
    repo.create_post_with_targets(
        db_path,
        post_id=str(uuid4()),
        idempotency_key="fb-reel-1",
        source=PostSource.CLI,
        video_path=str(video),
        video_sha256=f"{3:064d}",
        video_size=1000,
        thumbnail_path=None,
        title="Reel",
        description="desc",
        hashtags=[],
        privacy=Privacy.PUBLIC,
        ai_generated=True,
        probe=None,
        scheduled_at=None,
        targets_spec=[
            {
                "id": t_reel,
                "platform": "facebook",
                "account_ext": "PAGE_1",
                "effective_privacy": "DRAFT",
                "status": "queued",
                "options": {"mode": "reel"},
                "event_message": "queued",
            }
        ],
        now_utc=format_utc(clock.now()),
    )
    ctx = DbUploadContext(db_path, t_reel, store, clock)
    await ctx.save_session(session_ref="VID_1", session_uri="https://rupload.facebook.com/VID_1")

    seen_offset: str | None = None
    seen_video_state: str | None = None

    def xfer_handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen_offset
        seen_offset = request.headers.get("offset")
        return httpx.Response(200, json={"success": True})

    def finish_handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen_video_state
        body = request.content.decode("utf-8")
        assert "video_state=DRAFT" in body
        seen_video_state = "DRAFT"
        raise httpx.ReadTimeout("dropped finish reply")

    respx.get("https://graph.facebook.com/v27.0/VID_1").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": {
                    "uploading_phase": {"status": "in_progress", "bytes_transfered": 400},
                    "publishing_phase": {"status": "complete"},
                }
            },
        )
    )
    respx.post("https://rupload.facebook.com/VID_1").mock(side_effect=xfer_handler)
    respx.post("https://graph.facebook.com/v27.0/PAGE_1/video_reels").mock(
        side_effect=finish_handler
    )

    fb = FacebookUploader(settings, store, clock=clock)
    worker = Worker(
        settings,
        db_path,
        lock_path=tmp_path / "data" / "engine.lock",
        token_store=store,
        uploaders={Platform.FACEBOOK: fb},
        clock=clock,
    )
    await worker.run_forever(stop_after_idle=True)
    assert seen_offset == "400"
    assert seen_video_state == "DRAFT"  # Safe Mode never sent PUBLISHED
    assert repo.get_target(db_path, t_reel).status == JobStatus.PUBLISHED  # type: ignore[union-attr]

    # 2. Regular Page video with ambiguous commit -> UNKNOWN -> needs_review.
    from autoposter.core.models import UploadJob

    vid_job = UploadJob(
        target_id="v1",
        post_id="p1",
        platform=Platform.FACEBOOK,
        account_id=ids[Platform.FACEBOOK],
        account_external_id="PAGE_1",
        account_display_name="FB",
        video_path=video,
        video_size=1000,
        title="t",
        description="",
        requested_privacy=Privacy.PUBLIC,
        effective_privacy="DRAFT",
        ai_generated=False,
        safe_mode=True,
        commit_state=CommitState.SENT,
        options={"mode": "video"},
    )
    rec = await fb.reconcile(vid_job)
    assert rec.state == ReconcileState.UNKNOWN
    await fb.aclose()


@respx.mock
async def test_tiktok_206_416_403_http200_error_and_token_rotation(
    make_settings: Any, tmp_path: Path
) -> None:
    settings: Settings = make_settings(
        tiktok_client_key="tk", tiktok_client_secret="ts", chunk_size_mb=6
    )
    clock = FakeClock(datetime(2026, 12, 26, 2, 0, 0, tzinfo=UTC))
    db_path, _ = initialize_database(settings, clock=clock)
    store = _store(db_path)
    ids = _seed_all_three_accounts(db_path, store)
    tt_id = ids[Platform.TIKTOK]

    # 1. Token rotation persists new refresh token immediately.
    respx.post("https://open.tiktokapis.com/v2/oauth/token/").mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "tt-acc-new",
                "refresh_token": "tt-ref-NEW-999",
                "expires_in": 86400,
                "refresh_expires_in": 31536000,
                "scope": "user.info.basic video.upload",
            },
        )
    )
    tt = TikTokUploader(settings, store, clock=clock)
    tok = await tt.get_valid_access_token(tt_id, force_refresh=True)
    assert tok == "tt-acc-new"
    # Even if a brand-new TokenStore reads SQLite after a crash, new refresh token is safe!
    stored = store.get_token(tt_id, "user")
    assert stored is not None
    assert stored.refresh_token == "tt-ref-NEW-999"

    # 2. HTTP 200 containing spam_risk_too_many_pending_share -> QuotaError.
    video = tmp_path / "big.mp4"
    video.write_bytes(b"T" * 1000)
    t_id = str(uuid4())
    repo.create_post_with_targets(
        db_path,
        post_id=str(uuid4()),
        idempotency_key="tt-quota-1",
        source=PostSource.CLI,
        video_path=str(video),
        video_sha256=f"{4:064d}",
        video_size=1000,
        thumbnail_path=None,
        title="TT",
        description="",
        hashtags=[],
        privacy=Privacy.PRIVATE,
        ai_generated=False,
        probe=None,
        scheduled_at=None,
        targets_spec=[
            {
                "id": t_id,
                "platform": "tiktok",
                "account_ext": "TT_1",
                "effective_privacy": "inbox",
                "status": "queued",
                "options": {"mode": "draft", "caption": "cap"},
                "event_message": "queued",
            }
        ],
        now_utc=format_utc(clock.now()),
    )
    respx.post("https://open.tiktokapis.com/v2/post/publish/inbox/video/init/").mock(
        return_value=httpx.Response(
            200,
            json={"error": {"code": "spam_risk_too_many_pending_share", "message": "limit"}},
        )
    )
    worker = Worker(
        settings,
        db_path,
        lock_path=tmp_path / "data" / "engine.lock",
        token_store=store,
        uploaders={Platform.TIKTOK: tt},
        clock=clock,
    )
    ctx = DbUploadContext(db_path, t_id, store, clock)
    job = worker.build_upload_job(t_id)
    assert job is not None
    with pytest.raises(QuotaError):
        await tt.upload(job, ctx)

    # 3. 403 expired URL -> re-init -> 416 offset adjust -> 201 done -> tiktok_finish_in_app.
    init_calls = 0

    def init_seq(request: httpx.Request) -> httpx.Response:
        nonlocal init_calls
        init_calls += 1
        return httpx.Response(
            200,
            json={
                "error": {"code": "ok"},
                "data": {
                    "publish_id": f"pub-{init_calls}",
                    "upload_url": f"https://open-upload.tiktokapis.com/u/{init_calls}",
                },
            },
        )

    respx.post("https://open.tiktokapis.com/v2/post/publish/inbox/video/init/").mock(
        side_effect=init_seq
    )
    respx.put("https://open-upload.tiktokapis.com/u/1").mock(return_value=httpx.Response(403))
    u2_calls = 0

    def u2_seq(request: httpx.Request) -> httpx.Response:
        nonlocal u2_calls
        u2_calls += 1
        if u2_calls == 1:
            return httpx.Response(416, headers={"Range": "bytes=0-499"})
        assert request.headers["Content-Range"] == "bytes 500-999/1000"
        return httpx.Response(201)

    respx.put("https://open-upload.tiktokapis.com/u/2").mock(side_effect=u2_seq)
    outcome = await tt.upload(job, ctx)
    assert init_calls == 2
    assert outcome.pause_reason == PauseReason.TIKTOK_FINISH_IN_APP.value
    assert outcome.needs_processing is False
    await tt.aclose()


@pytest.mark.parametrize(
    ("policy", "expected_status"),
    [
        (MissedPolicy.SKIP, JobStatus.SKIPPED),
        (MissedPolicy.REQUIRE_MANUAL_CONFIRM, JobStatus.PAUSED_USER_ACTION),
        (MissedPolicy.POST_WITH_DELAY_STAGGER, JobStatus.QUEUED),
    ],
)
def test_missed_schedule_policies_after_two_day_jump(
    make_settings: Any,
    tmp_path: Path,
    policy: MissedPolicy,
    expected_status: JobStatus,
) -> None:
    settings: Settings = make_settings(missed_policy=policy, missed_grace_minutes=15)
    clock = FakeClock(datetime(2026, 12, 26, 0, 0, 0, tzinfo=UTC))
    db_path, _ = initialize_database(settings, clock=clock)
    video = tmp_path / "m.mp4"
    video.write_bytes(b"X" * 100)
    t_ids: list[str] = []
    for i in (1, 2):
        tid = str(uuid4())
        t_ids.append(tid)
        repo.create_post_with_targets(
            db_path,
            post_id=str(uuid4()),
            idempotency_key=f"miss-{policy.value}-{i}",
            source=PostSource.CLI,
            video_path=str(video),
            video_sha256=f"{i + 10:064d}",
            video_size=100,
            thumbnail_path=None,
            title=f"Missed {i}",
            description="",
            hashtags=[],
            privacy=Privacy.PRIVATE,
            ai_generated=False,
            probe=None,
            scheduled_at="2026-12-26T01:00:00Z",
            targets_spec=[
                {
                    "id": tid,
                    "platform": "youtube",
                    "effective_privacy": "private",
                    "status": "queued",
                    "options": {"made_for_kids": False},
                    "event_message": "queued",
                }
            ],
            now_utc=format_utc(clock.now()),
        )

    # Jump clock two days ahead!
    clock.advance(timedelta(days=2))
    apply_missed_schedule_policy(db_path, settings, clock=clock)

    t1 = repo.get_target(db_path, t_ids[0])
    t2 = repo.get_target(db_path, t_ids[1])
    assert t1 is not None and t2 is not None
    assert t1.status == expected_status
    assert t2.status == expected_status
    if policy == MissedPolicy.REQUIRE_MANUAL_CONFIRM:
        assert t1.pause_reason == PauseReason.MISSED_SCHEDULE.value
    if policy == MissedPolicy.POST_WITH_DELAY_STAGGER:
        p1 = repo.get_post_detail(db_path, t1.post_id).post  # type: ignore[union-attr]
        p2 = repo.get_post_detail(db_path, t2.post_id).post  # type: ignore[union-attr]
        assert sorted([p1.scheduled_at, p2.scheduled_at]) == [
            "2026-12-28T00:00:00Z",
            "2026-12-28T00:20:00Z",
        ]
