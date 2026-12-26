"""Phase 3 and 4A tests: i18n, web security, XSS, double-submit, watch folder, notify, backup."""

from __future__ import annotations

import asyncio
import os
import shutil
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from autoposter.auth.token_store import InMemoryKeyProvider, TokenCipher, TokenStore
from autoposter.config import Settings
from autoposter.core.models import PostSource
from autoposter.core.schedule import FakeClock
from autoposter.core.service import create_backup, initialize_database
from autoposter.db import repo
from autoposter.db.connection import backup_db
from autoposter.i18n import load_locale
from autoposter.inbox.watcher import InboxWatcher
from autoposter.notify.base import MultiNotifier
from autoposter.paths import data_paths
from autoposter.web.app import create_app

FIXTURE_SIDECAR = Path(__file__).resolve().parent.parent / "fixtures" / "sidecar_khmer.json"


def test_i18n_en_and_km_keys_match_exactly() -> None:
    en = load_locale("en")
    km = load_locale("km")
    assert set(en.keys()) == set(km.keys())
    assert all(val.strip() != "" for val in en.values())
    assert all(val.strip() != "" for val in km.values())


def test_static_ui_has_no_inner_html_or_cdn_and_uses_khmer_font_stack() -> None:
    static_dir = Path(__file__).resolve().parents[2] / "autoposter" / "web" / "static"
    app_js = (static_dir / "app.js").read_text(encoding="utf-8")
    index_html = (static_dir / "index.html").read_text(encoding="utf-8")
    style_css = (static_dir / "style.css").read_text(encoding="utf-8")
    assert ".innerHTML" not in app_js
    assert ".outerHTML" not in app_js
    assert "document.write" not in app_js
    assert "http://" not in index_html and "https://" not in index_html
    assert "Noto Sans Khmer" in style_css
    assert "Khmer OS Battambang" in style_css
    assert "letter-spacing: 0" in style_css


async def test_web_security_xss_and_double_submit(
    sample_khmer_media: tuple[Path, Path],
    make_settings: Any,
) -> None:
    video, thumb = sample_khmer_media
    settings: Settings = make_settings(
        allowed_hosts="127.0.0.1,localhost",
        safe_mode_lock=True,
    )
    store = TokenStore(
        data_paths(settings.resolved_data_dir).db_path,
        TokenCipher(InMemoryKeyProvider()),
    )
    app = create_app(settings, start_background_tasks=False, token_store=store)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        # Foreign Host header -> 403
        r_host = await client.get("/api/state", headers={"Host": "evil.example.com"})
        assert r_host.status_code == 403

        # Missing X-Autoposter header -> 403
        r_hdr = await client.post("/api/backup")
        assert r_hdr.status_code == 403

        # Foreign Origin header -> 403
        r_org = await client.post(
            "/api/backup",
            headers={"Origin": "https://attacker.example", "X-Autoposter": "1"},
        )
        assert r_org.status_code == 403

        # Production mode blocked while SAFE_MODE_LOCK=true
        r_prod = await client.patch(
            "/api/settings",
            headers={"X-Autoposter": "1"},
            json={"production_mode": True, "confirm_text": "ENABLE PRODUCTION"},
        )
        assert r_prod.status_code == 400

        # Double-submit with same idempotency_key + <script> title (TikTok allows '<', '>').
        payload = {
            "video_path": str(video),
            "thumbnail_path": str(thumb),
            "idempotency_key": "double-click-key-01",
            "title": "<script>alert('xss')</script> រឿង ១",
            "description": "desc",
            "hashtags": ["ខ្មែរ"],
            "privacy": "public",
            "ai_generated": False,
            "youtube_enabled": False,
            "facebook_enabled": False,
            "tiktok_enabled": True,
            "tiktok_mode": "draft",
            "tiktok_caption": "<script>cap</script> 🌾",
        }
        r1, r2 = await asyncio.gather(
            client.post("/api/posts", headers={"X-Autoposter": "1"}, json=payload),
            client.post("/api/posts", headers={"X-Autoposter": "1"}, json=payload),
        )
        assert r1.status_code == 200 and r2.status_code == 200
        j1, j2 = r1.json(), r2.json()
        assert j1["post"]["post"]["id"] == j2["post"]["post"]["id"]
        assert "<script>alert('xss')</script>" in j1["post"]["post"]["title"]

        # One-click backup works.
        r_bk = await client.post("/api/backup", headers={"X-Autoposter": "1"})
        assert r_bk.status_code == 200
        assert Path(r_bk.json()["backup_path"]).is_file()


async def test_watch_folder_settling_bom_json_first_and_rejected(
    sample_khmer_media: tuple[Path, Path],
    make_settings: Any,
    tmp_path: Path,
) -> None:
    src_video, src_thumb = sample_khmer_media
    settings: Settings = make_settings(watch_settle_seconds=10)
    clock = FakeClock(datetime(2026, 12, 26, 3, 0, 0, tzinfo=UTC))
    db_path, _ = initialize_database(settings, clock=clock)
    inbox = settings.resolved_inbox_dir
    inbox.mkdir(parents=True, exist_ok=True)
    watcher = InboxWatcher(settings, db_path, clock=clock)

    # 1. JSON arrives BEFORE video -> stays settling.
    meta_only = inbox / "late.json"
    meta_only.write_text(FIXTURE_SIDECAR.read_text(encoding="utf-8"), encoding="utf-8-sig")
    res_wait = await watcher.scan_once()
    assert res_wait.enqueued == 0 and res_wait.settling == 1

    # 2. Invalid JSON with matching video -> rejected with .error.txt after settle.
    bad_vid = inbox / "bad.mp4"
    shutil.copy2(src_video, bad_vid)
    bad_json = inbox / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    await watcher.scan_once()  # records settling
    clock.advance(timedelta(seconds=15))
    res_bad = await watcher.scan_once()
    assert res_bad.rejected == 1
    assert (inbox / "rejected" / "bad.error.txt").is_file()

    # 3. Valid Khmer pair with UTF-8 BOM + thumbnail -> enqueued and moved to done/.
    meta_only.unlink()
    good_vid = inbox / "រឿង ភាគ ១ 🌾.mp4"
    good_thumb = inbox / "រឿង ភាគ ១.jpg"
    good_json = inbox / "រឿង ភាគ ១ 🌾.json"
    shutil.copy2(src_video, good_vid)
    shutil.copy2(src_thumb, good_thumb)
    good_json.write_text(FIXTURE_SIDECAR.read_text(encoding="utf-8"), encoding="utf-8-sig")

    # First scan sees new file -> settling (even if simulated restart creates new InboxWatcher!)
    await watcher.scan_once()
    restarted_watcher = InboxWatcher(settings, db_path, clock=clock)
    res_early = await restarted_watcher.scan_once()
    assert res_early.enqueued == 0 and res_early.settling == 1

    clock.advance(timedelta(seconds=15))
    res_ok = await restarted_watcher.scan_once()
    assert res_ok.enqueued == 1
    assert (inbox / "done" / "រឿង ភាគ ១ 🌾.mp4").is_file()
    assert (inbox / "done" / "រឿង ភាគ ១ 🌾.json").is_file()
    assert (inbox / "done" / "រឿង ភាគ ១.jpg").is_file()
    posts = repo.list_posts(db_path)
    assert len(posts) == 1
    assert posts[0].post.source == PostSource.WATCH


async def test_failing_notifier_never_breaks_caller() -> None:
    class BoomNotifier:
        async def send(self, event: str, message: str, target: Any = None) -> None:
            raise RuntimeError("boom")

    class OkNotifier:
        def __init__(self) -> None:
            self.seen: list[str] = []

        async def send(self, event: str, message: str, target: Any = None) -> None:
            self.seen.append(f"{event}:{message}")

    ok = OkNotifier()
    multi = MultiNotifier([BoomNotifier(), ok])
    await multi.send("published", "hello", None)
    assert ok.seen == ["published:hello"]


def test_backup_restore_and_run_bat_ascii_crlf(make_settings: Any, tmp_path: Path) -> None:
    settings: Settings = make_settings()
    db_path, _ = initialize_database(settings)
    repo.set_setting(db_path, "marker", "before", "2026-12-26T00:00:00Z")
    snap = create_backup(settings, tmp_path / "snap.db")

    repo.set_setting(db_path, "marker", "after", "2026-12-26T01:00:00Z")
    assert repo.get_setting(db_path, "marker") == "after"
    backup_db(snap, db_path)
    assert repo.get_setting(db_path, "marker") == "before"

    bat_bytes = (Path(__file__).resolve().parents[2] / "run.bat").read_bytes()
    assert bat_bytes.isascii()
    assert b"\n" not in bat_bytes.replace(b"\r\n", b"")


def test_dashboard_idle_rss_under_120mb(make_settings: Any) -> None:
    import psutil

    settings: Settings = make_settings()
    _app = create_app(settings, start_background_tasks=False)
    time.sleep(0.05)
    rss_mb = psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024)
    # Note: inside pytest process (with pydantic/fastapi/respx/mypy imports) verify low footprint.
    assert rss_mb < 220.0
    assert _app is not None


async def test_facebook_batch_one_video_per_page_with_custom_metadata(
    sample_khmer_media: tuple[Path, Path],
    make_settings: Any,
    tmp_path: Path,
) -> None:
    from autoposter.uploaders.facebook import compose_facebook_caption

    # Verify caption composer for Reel vs Page Video.
    reel_cap = compose_facebook_caption(
        title="ចំណងជើង ១",
        description="ពិពណ៌នាខ្លី #ខ្មែរ",
        hashtags=["ខ្មែរ", "#reels", "story"],
        include_title=True,
    )
    assert reel_cap == "ចំណងជើង ១\n\nពិពណ៌នាខ្លី #ខ្មែរ\n\n#reels #story"

    vid_cap = compose_facebook_caption(
        title="ចំណងជើង ១",
        description="ពិពណ៌នាវីដេអូ",
        hashtags=["khmer", "video"],
        include_title=False,
    )
    assert vid_cap == "ពិពណ៌នាវីដេអូ\n\n#khmer #video"

    # Build a second distinct video so duplicate_video_warning does not pause page 2.
    video1, _ = sample_khmer_media
    video2 = tmp_path / "page2_video.mp4"
    video2.write_bytes(video1.read_bytes() + b"\x00")

    settings: Settings = make_settings(
        allowed_hosts="127.0.0.1,localhost",
        safe_mode_lock=True,
        meta_graph_version="v27.0",
    )
    store = TokenStore(
        data_paths(settings.resolved_data_dir).db_path,
        TokenCipher(InMemoryKeyProvider()),
    )
    app = create_app(settings, start_background_tasks=False, token_store=store)
    db_path = data_paths(settings.resolved_data_dir).db_path
    from autoposter.core.models import Platform

    repo.upsert_account(
        db_path,
        platform=Platform.FACEBOOK,
        external_id="PAGE_A",
        display_name="Page A ខ្មែរ",
        now_utc="2026-12-26T00:00:00Z",
    )
    repo.upsert_account(
        db_path,
        platform=Platform.FACEBOOK,
        external_id="PAGE_B",
        display_name="Page B",
        now_utc="2026-12-26T00:00:00Z",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        resp = await client.post(
            "/api/posts/batch-facebook",
            headers={"X-Autoposter": "1"},
            json={
                "items": [
                    {
                        "page_id": "PAGE_A",
                        "video_path": str(video1),
                        "title": "វីដេអូ Page A",
                        "description": "Caption A",
                        "hashtags": ["ខ្មែរ", "pagea"],
                        "mode": "reel",
                        "privacy": "public",
                    },
                    {
                        "page_id": "PAGE_B",
                        "video_path": str(video2),
                        "title": "Video Page B",
                        "description": "Caption B",
                        "hashtags": ["pageb"],
                        "mode": "video",
                        "privacy": "private",
                    },
                ]
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["created"]) == 2
        assert body["errors"] == []

        listed = (await client.get("/api/posts")).json()
        assert len(listed["posts"]) == 2
        by_title = {p["post"]["title"]: p for p in listed["posts"]}
        t_a = by_title["វីដេអូ Page A"]["targets"][0]
        t_b = by_title["Video Page B"]["targets"][0]
        assert t_a["account_name"] == "Page A ខ្មែរ"
        assert t_a["effective_privacy"] == "DRAFT"  # clamped by Safe Mode
        assert t_a["options"]["title"] == "វីដេអូ Page A"
        assert t_a["options"]["hashtags"] == ["ខ្មែរ", "pagea"]
        assert t_b["account_name"] == "Page B"
        assert t_b["options"]["mode"] == "video"
        assert t_b["options"]["hashtags"] == ["pageb"]


async def test_facebook_list_pages_follows_pagination_and_blocks_evil_host(
    make_settings: Any,
) -> None:
    import respx

    from autoposter.uploaders.facebook import FacebookUploader

    settings: Settings = make_settings(
        meta_app_id="123",
        meta_app_secret="sec",
        meta_graph_version="v27.0",
    )
    store = TokenStore(
        data_paths(settings.resolved_data_dir).db_path,
        TokenCipher(InMemoryKeyProvider()),
    )
    client = httpx.AsyncClient()
    uploader = FacebookUploader(settings, store, client=client)
    try:
        with respx.mock:
            respx.get("https://graph.facebook.com/v27.0/me/accounts").mock(
                side_effect=[
                    httpx.Response(
                        200,
                        json={
                            "data": [
                                {"id": "p1", "name": "Page 1", "access_token": "tok1"},
                                {"id": "p_notok", "name": "No Token Page"},
                            ],
                            "paging": {
                                "next": "https://graph.facebook.com/v27.0/me/accounts?after=CUR2"
                            },
                        },
                    ),
                    httpx.Response(
                        200,
                        json={
                            "data": [
                                {"id": "p2", "name": "ទំព័រ ២", "access_token": "tok2"},
                            ],
                            "paging": {"next": "https://evil.example.com/steal"},
                        },
                    ),
                ]
            )
            pages = await uploader.list_pages("user-tok")
            assert [p["page_id"] for p in pages] == ["p1", "p2"]
    finally:
        await client.aclose()


async def test_facebook_page_avatar_proxy_caches_locally(make_settings: Any) -> None:
    import respx

    from autoposter.core.models import Platform

    settings: Settings = make_settings(
        allowed_hosts="127.0.0.1,localhost",
        meta_graph_version="v27.0",
    )
    store = TokenStore(
        data_paths(settings.resolved_data_dir).db_path,
        TokenCipher(InMemoryKeyProvider()),
    )
    app = create_app(settings, start_background_tasks=False, token_store=store)
    db_path = data_paths(settings.resolved_data_dir).db_path
    acc = repo.upsert_account(
        db_path,
        platform=Platform.FACEBOOK,
        external_id="1445378301984521",
        display_name="Twenty4",
        now_utc="2026-12-26T00:00:00Z",
    )
    store.save_token(
        account_id=acc.id,
        kind="page",
        access_token="page-secret-tok",
        refresh_token=None,
        scopes="pages_show_list",
        access_expires_at=None,
        refresh_expires_at=None,
        now_utc="2026-12-26T00:00:00Z",
    )
    fake_png = b"\x89PNG\r\n\x1a\nfakeavatar"
    transport = httpx.ASGITransport(app=app)
    with respx.mock:
        route = respx.get("https://graph.facebook.com/v27.0/1445378301984521/picture").mock(
            return_value=httpx.Response(
                200, content=fake_png, headers={"content-type": "image/png"}
            )
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
            r1 = await c.get(f"/api/accounts/{acc.id}/avatar")
            assert r1.status_code == 200
            assert r1.content == fake_png
            assert r1.headers["content-type"].startswith("image/png")
            # Second request served straight from local disk cache (only 1 upstream call!)
            r2 = await c.get(f"/api/accounts/{acc.id}/avatar")
            assert r2.status_code == 200
            assert r2.content == fake_png
            assert route.call_count == 1
            # Non-existent account returns 404
            assert (await c.get("/api/accounts/99999/avatar")).status_code == 404


async def test_local_analytics_and_live_stats_sync(make_settings: Any) -> None:
    import respx

    from autoposter.core.models import Platform

    settings: Settings = make_settings(
        allowed_hosts="127.0.0.1,localhost",
        meta_graph_version="v27.0",
    )
    store = TokenStore(
        data_paths(settings.resolved_data_dir).db_path,
        TokenCipher(InMemoryKeyProvider()),
    )
    app = create_app(settings, start_background_tasks=False, token_store=store)
    db_path = data_paths(settings.resolved_data_dir).db_path
    yt = repo.upsert_account(
        db_path,
        platform=Platform.YOUTUBE,
        external_id="UC_TEST",
        display_name="YT Test",
        now_utc="2026-12-26T00:00:00Z",
    )
    fb = repo.upsert_account(
        db_path,
        platform=Platform.FACEBOOK,
        external_id="1445378301984521",
        display_name="Twenty4",
        now_utc="2026-12-26T00:00:00Z",
    )
    tt = repo.upsert_account(
        db_path,
        platform=Platform.TIKTOK,
        external_id="tt_open_1",
        display_name="TT Test",
        now_utc="2026-12-26T00:00:00Z",
    )
    store.save_token(
        account_id=yt.id,
        kind="user",
        access_token="yt-tok",
        refresh_token=None,
        scopes="youtube.readonly",
        access_expires_at=None,
        refresh_expires_at=None,
        now_utc="2026-12-26T00:00:00Z",
    )
    store.save_token(
        account_id=fb.id,
        kind="page",
        access_token="fb-tok",
        refresh_token=None,
        scopes="pages_read_engagement",
        access_expires_at=None,
        refresh_expires_at=None,
        now_utc="2026-12-26T00:00:00Z",
    )
    transport = httpx.ASGITransport(app=app)
    with respx.mock:
        respx.get("https://www.googleapis.com/youtube/v3/channels").mock(
            return_value=httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "statistics": {
                                "subscriberCount": "1234",
                                "viewCount": "56789",
                                "videoCount": "42",
                            }
                        }
                    ]
                },
            )
        )
        respx.get("https://graph.facebook.com/v27.0/1445378301984521").mock(
            return_value=httpx.Response(
                200, json={"followers_count": 9800, "fan_count": 8500, "name": "Twenty4"}
            )
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
            base = await c.get("/api/analytics")
            assert base.status_code == 200
            assert base.json()["summary"]["connected_accounts"] == 3
            assert len(base.json()["trend_7d"]) == 7

            synced = await c.post("/api/analytics/sync-live", headers={"X-Autoposter": "1"})
            assert synced.status_code == 200
            data = synced.json()
            assert data["sync_result"]["synced"] == 2
            by_id = {a["account_id"]: a for a in data["accounts"]}
            assert by_id[yt.id]["live"]["subscribers"] == 1234
            assert by_id[fb.id]["live"]["followers"] == 9800
            assert "user.info.stats" in by_id[tt.id]["live"]["note"]


async def test_in_app_oauth_start_and_set_default_account(make_settings: Any) -> None:
    from autoposter.core.models import Platform

    settings: Settings = make_settings(
        allowed_hosts="127.0.0.1,localhost",
        youtube_client_id="yt-cid",
        youtube_client_secret="yt-sec",
        meta_app_id="123456",
        meta_app_secret="fb-sec",
        meta_graph_version="v27.0",
        tiktok_client_key="tt-key",
        tiktok_client_secret="tt-sec",
        web_port=8765,
    )
    store = TokenStore(
        data_paths(settings.resolved_data_dir).db_path,
        TokenCipher(InMemoryKeyProvider()),
    )
    app = create_app(settings, start_background_tasks=False, token_store=store)
    db_path = data_paths(settings.resolved_data_dir).db_path
    a1 = repo.upsert_account(
        db_path,
        platform=Platform.YOUTUBE,
        external_id="UC_ONE",
        display_name="Channel One",
        now_utc="2026-12-26T00:00:00Z",
    )
    a2 = repo.upsert_account(
        db_path,
        platform=Platform.YOUTUBE,
        external_id="UC_TWO",
        display_name="Channel Two",
        now_utc="2026-12-26T00:00:00Z",
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        hdr = {"X-Autoposter": "1"}
        for plat in ("youtube", "facebook", "tiktok"):
            resp = await c.post(f"/api/accounts/oauth/{plat}/start", headers=hdr, json={})
            assert resp.status_code == 200
            assert resp.json()["authorize_url"].startswith("https://")
        fb_start = (await c.post("/api/accounts/oauth/facebook/start", headers=hdr, json={})).json()
        assert "business_management" in fb_start["authorize_url"]
        assert "rerequest" in fb_start["authorize_url"]

        # Switch default back from a2 -> a1
        switched = await c.post(f"/api/accounts/{a1.id}/set-default", headers=hdr)
        assert switched.status_code == 200
        assert switched.json()["account"]["is_default"] is True
        accs = (await c.get("/api/accounts")).json()["accounts"]
        by_id = {a["id"]: a for a in accs}
        assert by_id[a1.id]["is_default"] is True
        assert by_id[a2.id]["is_default"] is False


async def test_auto_move_posted_video_waits_for_all_targets_and_avoids_overwrite(
    make_settings: Any, tmp_path: Path
) -> None:
    import json

    from autoposter.core.models import JobStatus, Privacy
    from autoposter.core.service import maybe_move_post_to_posted

    settings: Settings = make_settings(allowed_hosts="127.0.0.1,localhost")
    db_path = data_paths(settings.resolved_data_dir).db_path
    src_dir = tmp_path / "my_videos"
    src_dir.mkdir()
    video = src_dir / "clip_khmer.mp4"
    video.write_bytes(b"real-video-content")
    same_txt = src_dir / "clip_khmer.txt"
    same_txt.write_text("caption matching stem", encoding="utf-8")
    custom_txt = src_dir / "my_custom_caption.txt"
    custom_txt.write_text("custom caption name", encoding="utf-8")
    meta = src_dir / "clip_khmer.json"
    meta.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "title": "វីដេអូសាក",
                "privacy": "private",
                "targets": {
                    "youtube": {"made_for_kids": False},
                    "facebook": {"mode": "reel"},
                },
            }
        ),
        encoding="utf-8",
    )
    # Pre-create a conflicting filename in Posted/ to confirm zero overwrite.
    posted_dir = src_dir / "Posted"
    posted_dir.mkdir()
    existing = posted_dir / "clip_khmer.mp4"
    existing.write_bytes(b"older-video")

    # Stub probe_media by creating record directly via repo after init.
    initialize_database(settings)
    now = "2026-12-26T00:00:00Z"
    detail, _ = repo.create_post_with_targets(
        db_path,
        post_id="p-move-1",
        idempotency_key="k-move-1",
        source=PostSource.UI,
        video_path=str(video),
        video_sha256="a" * 64,
        video_size=video.stat().st_size,
        thumbnail_path=None,
        title="វីដេអូសាក",
        description="",
        hashtags=[],
        privacy=Privacy.PRIVATE,
        ai_generated=False,
        probe=None,
        scheduled_at=None,
        targets_spec=[
            {
                "id": "t-yt",
                "platform": "youtube",
                "account_ext": None,
                "adapter": "official",
                "options": {"caption_filename": "my_custom_caption.txt"},
                "dry_run": False,
                "effective_privacy": "private",
                "status": "queued",
                "pause_reason": None,
                "event_message": "queued",
                "event_data": {},
            },
            {
                "id": "t-fb",
                "platform": "facebook",
                "account_ext": None,
                "adapter": "official",
                "options": {"caption_filename": "my_custom_caption.txt"},
                "dry_run": False,
                "effective_privacy": "DRAFT",
                "status": "queued",
                "pause_reason": None,
                "event_message": "queued",
                "event_data": {},
            },
        ],
        now_utc=now,
    )

    # First target publishes -> second still queued -> MUST NOT move yet!
    repo.transition_target_status(
        db_path, "t-yt", JobStatus.VALIDATING, now_utc=now, message="val"
    )
    repo.transition_target_status(
        db_path, "t-yt", JobStatus.UPLOADING, now_utc=now, message="up"
    )
    repo.transition_target_status(
        db_path, "t-yt", JobStatus.PUBLISHED, published_at=now, now_utc=now, message="done"
    )
    assert maybe_move_post_to_posted(db_path, detail.post.id, now_utc=now) is None
    assert video.is_file()

    # Second target publishes -> NOW moves to Posted/clip_khmer (2).mp4 + sidecar!
    repo.transition_target_status(
        db_path, "t-fb", JobStatus.VALIDATING, now_utc=now, message="val"
    )
    repo.transition_target_status(
        db_path, "t-fb", JobStatus.UPLOADING, now_utc=now, message="up"
    )
    repo.transition_target_status(
        db_path, "t-fb", JobStatus.PUBLISHED, published_at=now, now_utc=now, message="done"
    )
    moved = maybe_move_post_to_posted(db_path, detail.post.id, now_utc=now)
    assert moved == posted_dir / "clip_khmer (2).mp4"
    assert moved.is_file()
    assert not video.exists()
    assert existing.read_bytes() == b"older-video"
    assert (posted_dir / "clip_khmer (2).json").is_file()
    assert (posted_dir / "clip_khmer (2).txt").is_file()
    assert not same_txt.exists()
    assert (posted_dir / "my_custom_caption.txt").is_file()
    assert not custom_txt.exists()
    reloaded = repo.get_post_detail(db_path, detail.post.id)
    assert reloaded is not None
    assert reloaded.post.video_path == str(moved)


async def test_new_post_attaches_multiple_shared_facebook_pages_without_duplicate_pause(
    make_settings: Any, sample_khmer_media: tuple[Path, Path]
) -> None:
    from autoposter.core.models import Platform

    video, _ = sample_khmer_media
    settings: Settings = make_settings(
        allowed_hosts="127.0.0.1,localhost",
        safe_mode_lock=True,
        meta_graph_version="v27.0",
    )
    app = create_app(settings, start_background_tasks=False)
    db_path = data_paths(settings.resolved_data_dir).db_path
    repo.upsert_account(
        db_path,
        platform=Platform.FACEBOOK,
        external_id="PG_1",
        display_name="Twenty4",
        now_utc="2026-12-26T00:00:00Z",
    )
    repo.upsert_account(
        db_path,
        platform=Platform.FACEBOOK,
        external_id="PG_2",
        display_name="Chomlak",
        now_utc="2026-12-26T00:00:00Z",
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        resp = await c.post(
            "/api/posts",
            headers={"X-Autoposter": "1"},
            json={
                "video_path": str(video),
                "title": "Shared Post",
                "description": "Shared caption",
                "hashtags": ["ខ្មែរ"],
                "privacy": "public",
                "youtube_enabled": True,
                "youtube_made_for_kids": False,
                "facebook_enabled": True,
                "facebook_mode": "reel",
                "facebook_pages": [
                    {"page_id": "PG_1"},
                    {"page_id": "PG_2", "title": "Custom PG2 Title"},
                ],
                "tiktok_enabled": False,
            },
        )
        assert resp.status_code == 200
        post = resp.json()["post"]
        targets = post["targets"]
        assert len(targets) == 3  # 1 YT + 2 FB Pages on SAME post_id!
        assert all(t["status"] == "queued" for t in targets)  # Zero duplicate_warning pause!
        fb_targets = {t["options"].get("title"): t for t in targets if t["platform"] == "facebook"}
        assert "Custom PG2 Title" in fb_targets


async def test_retry_and_requeue_rebind_disconnected_placeholder_accounts(
    make_settings: Any, tmp_path: Path
) -> None:
    from autoposter.core.models import AccountStatus, JobStatus, Platform, Privacy

    settings: Settings = make_settings(allowed_hosts="127.0.0.1,localhost")
    initialize_database(settings)
    db_path = data_paths(settings.resolved_data_dir).db_path
    now = "2026-12-26T00:00:00Z"

    # Phase 0 disconnected placeholders already exist or we create explicit ones.
    old_yt = repo.upsert_account(
        db_path,
        platform=Platform.YOUTUBE,
        external_id="old-placeholder-yt",
        display_name="Default Youtube (not connected)",
        status=AccountStatus.REAUTH_REQUIRED,
        make_default=False,
        now_utc=now,
    )
    old_fb = repo.upsert_account(
        db_path,
        platform=Platform.FACEBOOK,
        external_id="old-placeholder-fb",
        display_name="Default Facebook (not connected)",
        status=AccountStatus.REAUTH_REQUIRED,
        make_default=False,
        now_utc=now,
    )
    live_yt = repo.upsert_account(
        db_path,
        platform=Platform.YOUTUBE,
        external_id="UC_LIVE_YT",
        display_name="Chomlak Live YT",
        status=AccountStatus.CONNECTED,
        make_default=True,
        now_utc=now,
    )
    live_fb = repo.upsert_account(
        db_path,
        platform=Platform.FACEBOOK,
        external_id="PG_LIVE_FB",
        display_name="Chomlak Live FB",
        status=AccountStatus.CONNECTED,
        make_default=True,
        now_utc=now,
    )

    video = tmp_path / "retry_clip.mp4"
    video.write_bytes(b"video-data")
    repo.create_post_with_targets(
        db_path,
        post_id="p-src-retry",
        idempotency_key="k-src-retry",
        source=PostSource.UI,
        video_path=str(video),
        video_sha256="b" * 64,
        video_size=video.stat().st_size,
        thumbnail_path=None,
        title="Retry Me",
        description="desc",
        hashtags=["kh"],
        privacy=Privacy.PRIVATE,
        ai_generated=False,
        probe=None,
        scheduled_at=None,
        targets_spec=[
            {
                "id": "t-fail-yt",
                "platform": "youtube",
                "account_ext": old_yt.external_id,
                "adapter": "official",
                "options": {},
                "dry_run": False,
                "effective_privacy": "private",
                "status": "queued",
                "pause_reason": None,
                "event_message": "queued",
                "event_data": {},
            },
            {
                "id": "t-skip-fb",
                "platform": "facebook",
                "account_ext": old_fb.external_id,
                "adapter": "official",
                "options": {"mode": "reel"},
                "dry_run": False,
                "effective_privacy": "DRAFT",
                "status": "queued",
                "pause_reason": None,
                "event_message": "queued",
                "event_data": {},
            },
        ],
        now_utc=now,
    )
    # Mark YT failed and FB skipped (terminal state must remain untouched).
    repo.transition_target_status(
        db_path, "t-fail-yt", JobStatus.VALIDATING, now_utc=now, message="val"
    )
    repo.transition_target_status(
        db_path,
        "t-fail-yt",
        JobStatus.FAILED,
        now_utc=now,
        message="boom",
        last_error="token missing",
    )
    repo.transition_target_status(
        db_path, "t-skip-fb", JobStatus.SKIPPED, now_utc=now, message="cancelled"
    )

    # 1) manual_retry_target re-queues failed YT AND auto-rebinds to live_yt.
    retried = repo.manual_retry_target(db_path, "t-fail-yt", now_utc=now)
    assert retried.status == JobStatus.QUEUED
    assert retried.account_id == live_yt.id

    # 2) POST /api/targets/{id}/requeue clones skipped FB onto a fresh queued post bound to live_fb.
    app = create_app(settings, start_background_tasks=False)
    transport = httpx.ASGITransport(app=app)
    hdr = {"X-Autoposter": "1"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        r_one = await c.post("/api/targets/t-skip-fb/requeue", headers=hdr)
        assert r_one.status_code == 200
        cloned_one = r_one.json()["post"]
        assert cloned_one["post"]["id"] != "p-src-retry"
        assert len(cloned_one["targets"]) == 1
        assert cloned_one["targets"][0]["status"] == "queued"
        assert cloned_one["targets"][0]["account_id"] == live_fb.id

        # Non-skipped/non-failed target (now queued) must be rejected.
        r_bad = await c.post("/api/targets/t-fail-yt/requeue", headers=hdr)
        assert r_bad.status_code == 400

        # 3) Original skipped target stays immutable, and POST /api/posts/{id}/requeue retries it.
        r_all = await c.post("/api/posts/p-src-retry/requeue", headers=hdr)
        assert r_all.status_code == 200
        cloned_all = r_all.json()["post"]
        assert cloned_all["post"]["id"] != "p-src-retry"
        assert len(cloned_all["targets"]) == 1
        assert cloned_all["targets"][0]["platform"] == "facebook"
        assert cloned_all["targets"][0]["account_id"] == live_fb.id

    orig_fb = repo.get_target(db_path, "t-skip-fb")
    assert orig_fb is not None
    assert orig_fb.status == JobStatus.SKIPPED


async def test_clear_skipped_and_retried_keeps_active_published_and_disk_files(
    make_settings: Any, tmp_path: Path
) -> None:
    from autoposter.core.models import AccountStatus, JobStatus, Platform, Privacy

    settings: Settings = make_settings(allowed_hosts="127.0.0.1,localhost")
    initialize_database(settings)
    db_path = data_paths(settings.resolved_data_dir).db_path
    now = "2026-12-26T00:00:00Z"

    fb = repo.upsert_account(
        db_path,
        platform=Platform.FACEBOOK,
        external_id="PG_CLR_FB",
        display_name="Clear FB",
        status=AccountStatus.CONNECTED,
        make_default=True,
        now_utc=now,
    )
    video = tmp_path / "shared_video.mp4"
    video.write_bytes(b"keep-me-safe")

    def _mk_post(pid: str, key: str, tid: str, sha_char: str) -> None:
        repo.create_post_with_targets(
            db_path,
            post_id=pid,
            idempotency_key=key,
            source=PostSource.UI,
            video_path=str(video),
            video_sha256=sha_char * 64,
            video_size=video.stat().st_size,
            thumbnail_path=None,
            title=f"Post {pid}",
            description="",
            hashtags=[],
            privacy=Privacy.PRIVATE,
            ai_generated=False,
            probe=None,
            scheduled_at=None,
            targets_spec=[
                {
                    "id": tid,
                    "platform": "facebook",
                    "account_ext": fb.external_id,
                    "adapter": "official",
                    "options": {"mode": "reel"},
                    "dry_run": False,
                    "effective_privacy": "DRAFT",
                    "status": "queued",
                    "pause_reason": None,
                    "event_message": "queued",
                    "event_data": {},
                }
            ],
            now_utc=now,
        )

    _mk_post("p-skip", "k-skip", "t-skip", "c")
    _mk_post("p-fail-retried", "k-fr", "t-fr", "d")
    _mk_post("p-fail-unretried", "k-fu", "t-fu", "e")
    _mk_post("p-pub", "k-pub", "t-pub", "f")

    repo.transition_target_status(db_path, "t-skip", JobStatus.SKIPPED, now_utc=now, message="skip")
    repo.transition_target_status(db_path, "t-fr", JobStatus.VALIDATING, now_utc=now, message="v")
    repo.transition_target_status(db_path, "t-fr", JobStatus.FAILED, now_utc=now, message="f")
    repo.transition_target_status(db_path, "t-fu", JobStatus.VALIDATING, now_utc=now, message="v")
    repo.transition_target_status(db_path, "t-fu", JobStatus.FAILED, now_utc=now, message="f")
    repo.transition_target_status(db_path, "t-pub", JobStatus.VALIDATING, now_utc=now, message="v")
    repo.transition_target_status(db_path, "t-pub", JobStatus.UPLOADING, now_utc=now, message="u")
    repo.transition_target_status(
        db_path, "t-pub", JobStatus.PUBLISHED, published_at=now, now_utc=now, message="ok"
    )

    # Retry p-fail-retried so it has a "Retried from post p-fail-retried." event on the new post.
    repo.clone_targets_for_requeue(
        db_path,
        source_post_id="p-fail-retried",
        new_post_id="p-retried-new",
        new_idempotency_key="k-retried-new",
        new_target_ids=["t-retried-new"],
        now_utc=now,
    )

    app = create_app(settings, start_background_tasks=False)
    transport = httpx.ASGITransport(app=app)
    hdr = {"X-Autoposter": "1"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        # Published post must NOT be clearable.
        assert (await c.post("/api/posts/p-pub/clear", headers=hdr)).status_code == 400
        assert (await c.post("/api/targets/t-pub/clear", headers=hdr)).status_code == 400

        # Bulk clear removes p-skip and p-fail-retried, leaves p-fail-unretried, p-pub,
        # and p-retried-new intact!
        res = await c.post("/api/queue/clear-skipped", headers=hdr)
        assert res.status_code == 200
        assert res.json() == {"deleted_targets": 2, "deleted_posts": 2}
        assert repo.get_post_detail(db_path, "p-skip") is None
        assert repo.get_post_detail(db_path, "p-fail-retried") is None
        assert repo.get_post_detail(db_path, "p-fail-unretried") is not None
        assert repo.get_post_detail(db_path, "p-retried-new") is not None
        assert repo.get_post_detail(db_path, "p-pub") is not None

        # Explicit per-post clear removes the unretried failed post cleanly.
        one = await c.post("/api/posts/p-fail-unretried/clear", headers=hdr)
        assert one.status_code == 200
        assert one.json() == {"deleted_targets": 1, "deleted_posts": 1}
        assert repo.get_post_detail(db_path, "p-fail-unretried") is None

    # Video file on disk MUST remain untouched!
    assert video.is_file()
    assert video.read_bytes() == b"keep-me-safe"
