"""Tests for the secret-free Hybrid Desktop Client."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from cloud_app.desktop_client.app import create_desktop_app
from cloud_app.desktop_client.broker_client import BrokerClient
from cloud_app.desktop_client.direct_upload import (
    TikTokDirectPostOptions,
    validate_tiktok_direct_post_options,
)


def test_desktop_client_contains_zero_secrets_or_server_imports() -> None:
    root = Path("cloud_app/desktop_client")
    forbidden_tokens = (
        "cloud_app.auth_server",
        "META_APP_SECRET",
        "TIKTOK_CLIENT_SECRET",
        "YOUTUBE_CLIENT_SECRET",
        "GOOGLE_LOGIN_CLIENT_SECRET",
        "MASTER_ENCRYPTION_KEY",
    )
    for path in root.rglob("*"):
        if path.is_file() and path.suffix in {".py", ".js", ".html", ".spec", ".ps1"}:
            text = path.read_text(encoding="utf-8")
            # build_exe.spec explicitly excludes cloud_app.auth_server
            for tok in forbidden_tokens:
                is_build_file = path.name in {"build_exe.spec", "build_exe.ps1"}
                if is_build_file and tok == "cloud_app.auth_server":
                    continue
                assert tok not in text, f"Forbidden token {tok} found in {path}"


def test_tiktok_direct_post_compliance_rules() -> None:
    creator_info: dict[str, Any] = {
        "creator_nickname": "Test",
        "privacy_level_options": ["PUBLIC_TO_EVERYONE", "SELF_ONLY"],
        "comment_disabled": False,
        "duet_disabled": True,
        "stitch_disabled": False,
        "max_video_post_duration_sec": 30,
    }
    # Empty privacy & unchecked consent rejected
    errs = validate_tiktok_direct_post_options(TikTokDirectPostOptions(), creator_info)
    assert any("privacy" in e.lower() for e in errs)
    assert any("consent" in e.lower() for e in errs)

    # Disallowed duet rejected
    errs_duet = validate_tiktok_direct_post_options(
        TikTokDirectPostOptions(
            privacy_level="PUBLIC_TO_EVERYONE", allow_duet=True, consent_confirmed=True
        ),
        creator_info,
    )
    assert any("duet" in e.lower() for e in errs_duet)

    # Branded content + SELF_ONLY rejected
    errs_bc = validate_tiktok_direct_post_options(
        TikTokDirectPostOptions(
            privacy_level="SELF_ONLY",
            commercial_content_toggle=True,
            brand_content_toggle=True,
            consent_confirmed=True,
        ),
        creator_info,
    )
    assert any("branded" in e.lower() for e in errs_bc)

    # Duration exceeded rejected
    errs_dur = validate_tiktok_direct_post_options(
        TikTokDirectPostOptions(
            privacy_level="PUBLIC_TO_EVERYONE",
            video_duration_seconds=45.0,
            consent_confirmed=True,
        ),
        creator_info,
    )
    assert any("duration" in e.lower() for e in errs_dur)

    # Valid compliant payload passes
    assert (
        validate_tiktok_direct_post_options(
            TikTokDirectPostOptions(
                title="សួស្តី TikTok",
                privacy_level="PUBLIC_TO_EVERYONE",
                allow_comment=True,
                allow_duet=False,
                allow_stitch=False,
                commercial_content_toggle=True,
                brand_organic_toggle=True,
                is_aigc=True,
                consent_confirmed=True,
                video_duration_seconds=15.0,
            ),
            creator_info,
        )
        == []
    )


@pytest.mark.asyncio
@respx.mock
async def test_desktop_fb_batch_one_video_per_page_and_work_history(tmp_path: Path) -> None:
    vid1 = tmp_path / "p1.mp4"
    vid2 = tmp_path / "p2.mp4"
    vid1.write_bytes(b"video-bytes-1")
    vid2.write_bytes(b"video-bytes-2")

    respx.post("https://auth.example.test/api/broker/token/facebook/101").mock(
        return_value=httpx.Response(200, json={"access_token": "tok-101"})
    )
    respx.post("https://auth.example.test/api/broker/token/facebook/202").mock(
        return_value=httpx.Response(200, json={"access_token": "tok-202"})
    )
    respx.post("https://graph.facebook.com/v27.0/101/video_reels").mock(
        side_effect=[
            httpx.Response(
                200,
                json={"video_id": "v101", "upload_url": "https://graph-video.facebook.com/up/101"},
            ),
            httpx.Response(200, json={"success": True}),
        ]
    )
    respx.post("https://graph.facebook.com/v27.0/202/video_reels").mock(
        side_effect=[
            httpx.Response(
                200,
                json={"video_id": "v202", "upload_url": "https://graph-video.facebook.com/up/202"},
            ),
            httpx.Response(200, json={"success": True}),
        ]
    )
    respx.post("https://graph-video.facebook.com/up/101").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    respx.post("https://graph-video.facebook.com/up/202").mock(
        return_value=httpx.Response(200, json={"success": True})
    )

    broker = BrokerClient("https://auth.example.test", bearer_token="user-sess")
    upload_http = httpx.AsyncClient()
    app = create_desktop_app(
        db_path=tmp_path / "desk.db",
        broker_client=broker,
        upload_client=upload_http,
    )
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8766") as c:
            res = await c.post(
                "/api/post/facebook-batch",
                json={
                    "items": [
                        {
                            "page_id": "101",
                            "page_name": "Page One",
                            "video_path": str(vid1),
                            "title": "Title One",
                            "description": "Cap One",
                            "hashtags": ["one"],
                            "publish_state": "DRAFT",
                        },
                        {
                            "page_id": "202",
                            "page_name": "ទំព័រ២",
                            "video_path": str(vid2),
                            "title": "ចំណងជើង២",
                            "description": "អត្ថបទ២",
                            "hashtags": ["ខ្មែរ"],
                            "publish_state": "PUBLISHED",
                        },
                    ]
                },
            )
            assert res.status_code == 200
            results = res.json()["results"]
            assert len(results) == 2
            assert all(r["ok"] for r in results)

            jobs = (await c.get("/api/jobs")).json()["jobs"]
            assert len(jobs) == 2
            assert all(j["status"] == "published" for j in jobs)
            assert all(len(j["events"]) == 3 for j in jobs)
    finally:
        await upload_http.aclose()
        await broker.aclose()


def test_desktop_client_static_ui_security() -> None:
    static_dir = Path("cloud_app/desktop_client/static")
    html_text = (static_dir / "index.html").read_text(encoding="utf-8")
    js_text = (static_dir / "app.js").read_text(encoding="utf-8")
    css_text = (static_dir / "style.css").read_text(encoding="utf-8")
    assert "http://" not in html_text or html_text.count("http://127.0.0.1:8780") == 1
    assert "https://" not in html_text
    for forbidden in (".innerHTML", ".outerHTML", "document.write"):
        assert forbidden not in js_text
    assert "Noto Sans Khmer" in css_text
    assert "letter-spacing: 0" in css_text


@pytest.mark.asyncio
@respx.mock
async def test_multi_platform_post_schedule_auto_posts_when_due(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    from cloud_app.desktop_client.local_queue import LocalJobQueue

    video = tmp_path / "promo.mp4"
    video.write_bytes(b"mp4-content")
    future_dt = datetime.now(UTC) + timedelta(hours=2)
    future_iso = future_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    earlier_dt = future_dt - timedelta(minutes=10)
    earlier_iso = earlier_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    due_iso = (
        (future_dt + timedelta(seconds=5)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    past_iso = (
        (datetime.now(UTC) - timedelta(hours=1))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )

    respx.get("https://auth.example.test/api/broker/tiktok/tt-1/creator-info").mock(
        return_value=httpx.Response(
            200,
            json={
                "open_id": "tt-1",
                "creator_info": {
                    "creator_nickname": "Khmer Creator",
                    "privacy_level_options": ["PUBLIC_TO_EVERYONE", "SELF_ONLY"],
                    "comment_disabled": False,
                    "duet_disabled": False,
                    "stitch_disabled": False,
                    "max_video_post_duration_sec": 60,
                },
            },
        )
    )
    respx.post("https://auth.example.test/api/broker/token/youtube/yt-ch").mock(
        return_value=httpx.Response(200, json={"access_token": "yt-tok"})
    )
    respx.post("https://auth.example.test/api/broker/token/facebook/101").mock(
        return_value=httpx.Response(200, json={"access_token": "fb-tok-101"})
    )
    respx.post("https://auth.example.test/api/broker/token/tiktok/tt-1").mock(
        return_value=httpx.Response(200, json={"access_token": "tt-tok"})
    )
    respx.post("https://www.googleapis.com/upload/youtube/v3/videos").mock(
        return_value=httpx.Response(
            200, headers={"Location": "https://www.googleapis.com/upload/session/1"}
        )
    )
    respx.put("https://www.googleapis.com/upload/session/1").mock(
        return_value=httpx.Response(200, json={"id": "yt-vid-1"})
    )
    respx.post("https://graph.facebook.com/v27.0/101/video_reels").mock(
        side_effect=[
            httpx.Response(
                200,
                json={"video_id": "fb-vid-1", "upload_url": "https://graph-video.facebook.com/up/1"},
            ),
            httpx.Response(200, json={"success": True}),
        ]
    )
    respx.post("https://graph-video.facebook.com/up/1").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    respx.post("https://open.tiktokapis.com/v2/post/publish/video/init/").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "publish_id": "tt-pub-1",
                    "upload_url": "https://open-upload.tiktokapis.com/up/1",
                },
                "error": {"code": "ok"},
            },
        )
    )
    respx.put("https://open-upload.tiktokapis.com/up/1").mock(
        return_value=httpx.Response(200)
    )

    broker = BrokerClient("https://auth.example.test", bearer_token="sess-1")
    up_http = httpx.AsyncClient()
    app = create_desktop_app(
        db_path=tmp_path / "sched.db",
        broker_client=broker,
        upload_client=up_http,
        start_scheduler=False,
    )
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8766") as c:
            # Past schedule rejected
            bad = await c.post(
                "/api/schedule/create",
                json={
                    "video_path": str(video),
                    "title": "Late",
                    "scheduled_at": past_iso,
                    "youtube": {"channel_id": "yt-ch"},
                },
            )
            assert bad.status_code == 400

            # Non-compliant TikTok rejected up front (nothing scheduled!)
            bad_tt = await c.post(
                "/api/schedule/create",
                json={
                    "video_path": str(video),
                    "title": "Bad TT",
                    "scheduled_at": future_iso,
                    "tiktok": {
                        "open_id": "tt-1",
                        "options": {"privacy_level": "", "consent_confirmed": False},
                    },
                },
            )
            assert bad_tt.status_code == 400
            assert (await c.get("/api/jobs")).json()["jobs"] == []

            # Schedule ALL 3 platforms together
            ok = await c.post(
                "/api/schedule/create",
                json={
                    "video_path": str(video),
                    "title": "វីដេអូកំណត់ម៉ោង",
                    "description": "Auto-post test",
                    "hashtags": ["ខ្មែរ"],
                    "scheduled_at": future_iso,
                    "youtube": {"channel_id": "yt-ch", "channel_name": "My YT"},
                    "facebook_pages": [
                        {"page_id": "101", "page_name": "Page 101", "publish_state": "DRAFT"}
                    ],
                    "tiktok": {
                        "open_id": "tt-1",
                        "account_name": "Khmer Creator",
                        "options": {
                            "privacy_level": "SELF_ONLY",
                            "consent_confirmed": True,
                            "video_duration_seconds": 15.0,
                        },
                    },
                },
            )
            assert ok.status_code == 200
            jobs = ok.json()["jobs"]
            assert len(jobs) == 3
            assert all(j["status"] == "scheduled" for j in jobs)
            assert len({j["group_id"] for j in jobs}) == 1

            # Running scheduler before due time executes nothing
            ran_early = await app.state.run_scheduler_once(now_utc=earlier_iso)
            assert ran_early == []

            # Running scheduler at due time auto-posts ALL 3 platforms!
            ran_due = await app.state.run_scheduler_once(now_utc=due_iso)
            assert len(ran_due) == 3
            assert all(r["ok"] for r in ran_due)

            all_jobs = (await c.get("/api/jobs")).json()["jobs"]
            assert all(j["status"] == "published" for j in all_jobs)

            # Cancel flow on a fresh scheduled job
            c_job = await c.post(
                "/api/schedule/create",
                json={
                    "video_path": str(video),
                    "title": "Cancel Me",
                    "scheduled_at": future_iso,
                    "youtube": {"channel_id": "yt-ch"},
                },
            )
            cj_id = c_job.json()["jobs"][0]["id"]
            cancelled = await c.post(f"/api/jobs/{cj_id}/cancel")
            assert cancelled.status_code == 200
            assert cancelled.json()["job"]["status"] == "cancelled"

        # Test crash recovery for interrupted 'uploading' job
        q: LocalJobQueue = app.state.queue
        stuck = q.create_job(
            platform="youtube",
            account_id="yt-ch",
            account_name="My YT",
            video_path=str(video),
            title="Stuck",
            caption="",
            options={},
        )
        q.transition(stuck["id"], "uploading", "Simulating crash.")
        assert q.recover_interrupted() == 1
        reloaded = next(j for j in q.list_jobs() if j["id"] == stuck["id"])
        assert reloaded["status"] == "failed"
    finally:
        await up_http.aclose()
        await broker.aclose()


def test_file_integrity_manifest_detects_tampering(tmp_path: Path) -> None:
    from cloud_app.desktop_client.integrity import verify_manifest, write_manifest

    app_dir = tmp_path / "pkg"
    app_dir.mkdir()
    (app_dir / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (app_dir / "ui.js").write_text("console.log(1);\n", encoding="utf-8")
    write_manifest(app_dir)

    clean = verify_manifest(app_dir)
    assert clean["ok"] is True
    assert clean["manifest_present"] is True

    # Modify 1 file, add 1 file, delete 1 file
    (app_dir / "main.py").write_text("print('HACKED')\n", encoding="utf-8")
    (app_dir / "evil.py").write_text("import os\n", encoding="utf-8")
    (app_dir / "ui.js").unlink()

    tampered = verify_manifest(app_dir)
    assert tampered["ok"] is False
    assert tampered["modified"] == ["main.py"]
    assert tampered["added"] == ["evil.py"]
    assert tampered["deleted"] == ["ui.js"]


@pytest.mark.asyncio
async def test_desktop_hides_docs_server_url_and_blocks_bad_video_ext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DAVIN_LOCK_SERVER_URL", "true")
    app = create_desktop_app(
        db_path=tmp_path / "sec.db",
        server_url="https://hidden-dev.example.test",
        start_scheduler=False,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8766") as c:
        for hidden_path in ("/openapi.json", "/docs", "/redoc"):
            assert (await c.get(hidden_path)).status_code == 404

        sess = (await c.get("/api/session")).json()
        assert sess["server_locked"] is True
        assert "server_url" not in sess
        assert "hidden-dev.example.test" not in str(sess)

        exe_file = tmp_path / "malware.exe"
        exe_file.write_bytes(b"MZ")
        bad = await c.post(
            "/api/schedule/create",
            json={
                "video_path": str(exe_file),
                "title": "Blocked",
                "youtube": {"channel_id": "ch1"},
            },
        )
        assert bad.status_code == 400


@pytest.mark.asyncio
async def test_desktop_analytics_overview_and_per_account(tmp_path: Path) -> None:
    from cloud_app.desktop_client.local_queue import LocalJobQueue

    app = create_desktop_app(
        db_path=tmp_path / "an.db",
        server_url="https://auth.example.test",
        start_scheduler=False,
    )
    q: LocalJobQueue = app.state.queue
    j1 = q.create_job(
        platform="facebook",
        account_id="p24",
        account_name="Twenty4",
        video_path=str(tmp_path / "v.mp4"),
        title="Video 1",
        caption="cap",
        options={},
    )
    q.transition(j1["id"], "published", "Done")
    q.create_job(
        platform="youtube",
        account_id="yt1",
        account_name="My Channel",
        video_path=str(tmp_path / "v.mp4"),
        title="Video 2",
        caption="cap",
        options={},
        scheduled_at="2099-01-01T00:00:00Z",
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8766") as c:
        res = await c.get("/api/analytics")
        assert res.status_code == 200
        body = res.json()
        assert body["summary"]["total"] == 2
        assert body["summary"]["published"] == 1
        assert body["summary"]["scheduled"] == 1
        assert len(body["trend_7d"]) == 7
        assert {a["display_name"] for a in body["accounts"]} == {"Twenty4", "My Channel"}
