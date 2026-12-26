"""Tests covering Studio Pro tools (#1-#28) and >10 Facebook Pages scalability."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from autoposter.config import Settings
from autoposter.core.models import AccountStatus, JobStatus, Platform, PostSource, Privacy
from autoposter.core.service import initialize_database
from autoposter.core.studio_utils import (
    compute_next_slot,
    expand_spintax,
    is_within_night_window,
    parse_caption_txt,
    scan_batch_folder,
    vary_hashtags,
)
from autoposter.db import repo, repo_studio
from autoposter.paths import data_paths
from autoposter.web.app import create_app


def test_smart_caption_parser_spintax_slots_and_night_window() -> None:
    raw = (
        "\ufeff💡 ទីក្រុងកញ្ចក់\r\n"
        "អត្ថបទខ្លី\r\n\r\n"
        "#PageTwenty4 #KhmerReels #Cambodia\r\n"
        "#PageTwenty4 #KhmerReels #Cambodia\r\n\r\n"
        "--- Pinned Comment ---\r\n"
        "💬 មតិដំបូង!\r\n"
    )
    parsed = parse_caption_txt(raw)
    assert parsed["removed_duplicates"] >= 1
    assert parsed["description"].count("#PageTwenty4") == 1
    assert "Pinned Comment" not in parsed["description"]
    assert parsed["first_comment"] == "💬 មតិដំបូង!"
    assert "PageTwenty4" in parsed["hashtags"]

    s0 = expand_spintax("{សួស្ដី|ជម្រាបសួរ} {A|B}", seed_index=0)
    s1 = expand_spintax("{សួស្ដី|ជម្រាបសួរ} {A|B}", seed_index=1)
    assert s0 == "សួស្ដី A"
    assert s1 == "ជម្រាបសួរ B"
    assert len(vary_hashtags(["a", "b", "c"], seed_index=2)) == 3

    nxt = compute_next_slot(
        [{"time_hhmm": "19:00", "days_csv": "0,1,2,3,4,5,6", "enabled": 1}],
        {"2026-12-26T19:00"},
        now_utc=datetime(2026, 12, 26, 10, 0, tzinfo=UTC),  # 17:00 ICT
        tz_name="Asia/Phnom_Penh",
    )
    assert nxt == "2026-12-27T19:00"

    assert is_within_night_window("23:30", "23:00", "06:00") is True
    assert is_within_night_window("03:15", "23:00", "06:00") is True
    assert is_within_night_window("14:00", "23:00", "06:00") is False


async def test_studio_api_endpoints_and_over_ten_facebook_pages(
    make_settings: Any, tmp_path: Path, sample_khmer_media: tuple[Path, Path]
) -> None:
    video, _ = sample_khmer_media
    settings: Settings = make_settings(allowed_hosts="127.0.0.1,localhost")
    initialize_database(settings)
    db_path = data_paths(settings.resolved_data_dir).db_path
    now = "2026-12-26T00:00:00Z"

    # Connect 12 Facebook Pages (>10!) to verify zero hardcoded cap.
    page_ids: list[str] = []
    acc_ids: list[int] = []
    for i in range(1, 13):
        pid = f"PG_{i:02d}"
        acc = repo.upsert_account(
            db_path,
            platform=Platform.FACEBOOK,
            external_id=pid,
            display_name=f"Page {i:02d}",
            status=AccountStatus.CONNECTED,
            make_default=(i == 1),
            now_utc=now,
        )
        page_ids.append(pid)
        acc_ids.append(acc.id)

    # Batch folder setup
    folder = tmp_path / "season1"
    folder.mkdir()
    ep1 = folder / "ep1.mp4"
    ep1.write_bytes(video.read_bytes())
    (folder / "ep1.txt").write_text(
        "{សួស្ដី|ជម្រាបសួរ} Ep1\n#Khmer #Reels\n#Khmer #Reels\n--- Pinned Comment ---\nFirst!",
        encoding="utf-8",
    )
    assert len(scan_batch_folder(folder)) == 1

    # Old copy inside data/uploads/Posted/ to test retention cleanup safely.
    posted_dir = data_paths(settings.resolved_data_dir).root / "uploads" / "Posted"
    posted_dir.mkdir(parents=True, exist_ok=True)
    stale = posted_dir / "old_copy.mp4"
    stale.write_bytes(b"old-data")
    old_ts = time.time() - 40 * 86400
    import os

    os.utime(stale, (old_ts, old_ts))

    app = create_app(settings, start_background_tasks=False)
    transport = httpx.ASGITransport(app=app)
    hdr = {"X-Autoposter": "1"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        # Groups (all 12 pages)
        grp = await c.post(
            "/api/studio/groups",
            headers=hdr,
            json={"name": "All Twelve", "account_ids": acc_ids},
        )
        assert grp.status_code == 200
        assert len(grp.json()["group"]["account_ids"]) == 12

        # Templates (+ watermark & outro fields)
        tpl = await c.put(
            "/api/studio/templates",
            headers=hdr,
            json={
                "account_id": acc_ids[0],
                "cta_text": "Follow us!",
                "hashtags": ["Page01", "Khmer"],
                "watermark_corner": "top_right",
            },
        )
        assert tpl.status_code == 200

        # Posting slots + next slot
        sl = await c.post(
            "/api/studio/slots",
            headers=hdr,
            json={"label": "Evening", "time_hhmm": "20:00"},
        )
        assert sl.status_code == 200
        nxt = await c.post("/api/studio/slots/next", headers=hdr)
        assert nxt.status_code == 200
        assert nxt.json()["next_slot"] is not None

        # Batch scan + queue onto ALL 12 Facebook Pages at once!
        scan = await c.post(
            "/api/studio/batch-folder/scan", headers=hdr, json={"folder_path": str(folder)}
        )
        assert scan.status_code == 200
        items = scan.json()["items"]
        queued = await c.post(
            "/api/studio/batch-folder/queue",
            headers=hdr,
            json={
                "items": items,
                "facebook_page_ids": page_ids,
                "use_spintax": True,
                "auto_slots": True,
            },
        )
        assert queued.status_code == 200
        pid_created = queued.json()["created"][0]["post_id"]
        detail = repo.get_post_detail(db_path, pid_created)
        assert detail is not None
        assert len(detail.targets) == 12  # All 12 FB Pages attached cleanly!

        # Reschedule + Archive / Unarchive
        assert (
            await c.post(
                f"/api/studio/posts/{pid_created}/reschedule",
                headers=hdr,
                json={"scheduled_at": "2026-12-30T19:00"},
            )
        ).status_code == 200
        assert (
            await c.post(f"/api/studio/posts/{pid_created}/archive", headers=hdr)
        ).status_code == 200
        assert pid_created in (await c.get("/api/studio/archived")).json()["post_ids"]
        assert (
            await c.post(f"/api/studio/posts/{pid_created}/unarchive", headers=hdr)
        ).status_code == 200

        # Multi-Page Choose File upload (3 Pages via browser upload path!)
        meta = {
            "schema_version": 1,
            "title": "Uploaded Shared",
            "privacy": "private",
            "facebook_pages": [
                {"page_id": page_ids[0]},
                {"page_id": page_ids[1], "title": "P2 Upload Title"},
                {"page_id": page_ids[2]},
            ],
            "targets": {"facebook": {"mode": "reel"}},
        }
        up = await c.post(
            "/api/posts/upload",
            headers=hdr,
            files={"video": ("clip.mp4", video.read_bytes(), "video/mp4")},
            data={"metadata": json.dumps(meta)},
        )
        assert up.status_code == 200, up.text
        assert len(up.json()["post"]["targets"]) == 3

        # AI config never leaks api_key + offline Khmer generator works
        await c.put(
            "/api/studio/ai-config",
            headers=hdr,
            json={"provider": "offline", "api_key": "super-secret-xyz"},
        )
        ai_get = (await c.get("/api/studio/ai-config")).json()
        assert ai_get["has_api_key"] is True
        assert "super-secret-xyz" not in json.dumps(ai_get)
        sug = (
            await c.post(
                "/api/studio/ai/suggest",
                headers=hdr,
                json={"topic": "តេស្ត", "page_name": "Twenty4"},
            )
        ).json()
        assert sug["provider"] == "offline"
        assert "តេស្ត" in sug["title"]

        # CSV export starts with UTF-8 BOM for Excel Khmer rendering
        csv_resp = await c.get("/api/studio/export/csv")
        assert csv_resp.status_code == 200
        assert csv_resp.content.startswith(b"\xef\xbb\xbf")

        # Runtime Pause / Speed Cap / Night Mode
        rt = await c.patch(
            "/api/studio/runtime",
            headers=hdr,
            json={"queue_paused": True, "upload_limit_mbps": 2.5, "night_mode_enabled": True},
        )
        assert rt.status_code == 200
        assert rt.json()["queue_paused"] is True
        assert rt.json()["upload_limit_mbps"] == 2.5

        # Delayed comments + Comment templates
        assert (
            await c.post(
                "/api/studio/comment-templates",
                headers=hdr,
                json={"name": "Link", "body": "Join Telegram!"},
            )
        ).status_code == 200
        dc = await c.post(
            "/api/studio/delayed-comments",
            headers=hdr,
            json={
                "account_id": acc_ids[0],
                "platform_post_id": "123",
                "comment_text": "Delayed CTA",
                "run_at": "2026-12-30T19:15:00Z",
            },
        )
        assert dc.status_code == 200

        # Storage cleanup deletes ONLY old copy in data/uploads/Posted/ (original ep1 safe!)
        clean = await c.post(
            "/api/studio/storage/cleanup-posted", headers=hdr, json={"retention_days": 30}
        )
        assert clean.status_code == 200
        assert clean.json()["removed"] == 1
        assert not stale.exists()
        assert ep1.is_file()

        # Quotas & Speed + Live FB status
        qs = (await c.get("/api/studio/quotas-speed")).json()
        assert "youtube_soft_limit" in qs
        fb_st = (await c.get("/api/studio/fb-live-auth/status")).json()
        assert fb_st["fb_pages_count"] == 12

        # Cleanup unused placeholders
        repo_studio.ensure_studio_tables(db_path)
        assert (
            await c.post("/api/studio/accounts/cleanup-placeholders", headers=hdr)
        ).status_code == 200


async def test_telegram_setup_detect_chat_and_test_alert(make_settings: Any) -> None:
    import respx

    settings: Settings = make_settings(allowed_hosts="127.0.0.1,localhost")
    initialize_database(settings)
    app = create_app(settings, start_background_tasks=False)
    transport = httpx.ASGITransport(app=app)
    hdr = {"X-Autoposter": "1"}
    fake_tok = "123456:TESTTOKEN_SECRET"

    with respx.mock:
        respx.get(f"https://api.telegram.org/bot{fake_tok}/getUpdates").mock(
            return_value=httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "message": {
                                "chat": {
                                    "id": 987654321,
                                    "first_name": "Davin",
                                    "username": "davin_test",
                                    "type": "private",
                                }
                            }
                        }
                    ],
                },
            )
        )
        send_route = respx.post(f"https://api.telegram.org/bot{fake_tok}/sendMessage").mock(
            return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
            det = await c.post(
                "/api/studio/telegram/detect-chat",
                headers=hdr,
                json={"bot_token": fake_tok},
            )
            assert det.status_code == 200
            chats = det.json()["chats"]
            assert chats[0]["chat_id"] == "987654321"
            assert chats[0]["title"] == "Davin"

            saved = await c.put(
                "/api/studio/telegram",
                headers=hdr,
                json={"bot_token": fake_tok, "chat_id": "987654321"},
            )
            assert saved.status_code == 200
            assert saved.json()["configured"] is True
            assert fake_tok not in json.dumps(saved.json())

            got = (await c.get("/api/studio/telegram")).json()
            assert got["configured"] is True
            assert got["chat_id"] == "987654321"
            assert fake_tok not in json.dumps(got)

            sent = await c.post(
                "/api/studio/notify/test", headers=hdr, json={"message": "Hello Khmer ខ្មែរ!"}
            )
            assert sent.status_code == 200
            assert sent.json()["telegram_sent"] is True
            assert send_route.call_count == 1


async def test_sync_fb_pages_discovers_new_pages_without_relogin(make_settings: Any) -> None:
    import respx

    from autoposter.auth.token_store import InMemoryKeyProvider, TokenCipher, TokenStore

    settings: Settings = make_settings(
        allowed_hosts="127.0.0.1,localhost",
        meta_graph_version="v27.0",
    )
    initialize_database(settings)
    db_path = data_paths(settings.resolved_data_dir).db_path
    store = TokenStore(db_path, TokenCipher(InMemoryKeyProvider()))
    now = "2026-12-26T00:00:00Z"

    existing = repo.upsert_account(
        db_path,
        platform=Platform.FACEBOOK,
        external_id="PG_OLD",
        display_name="Old Page",
        make_default=True,
        now_utc=now,
    )
    store.save_token(
        account_id=existing.id,
        kind="user",
        access_token="user-tok-long",
        refresh_token=None,
        scopes="pages_show_list pages_manage_posts business_management",
        access_expires_at=None,
        refresh_expires_at=None,
        now_utc=now,
    )
    app = create_app(settings, start_background_tasks=False, token_store=store)
    transport = httpx.ASGITransport(app=app)
    with respx.mock:
        respx.get("https://graph.facebook.com/v27.0/me/accounts").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "PG_OLD", "name": "Old Page", "access_token": "tok-old"},
                        {"id": "PG_NEW_11", "name": "Brand New Page 11", "access_token": "tok-11"},
                    ]
                },
            )
        )
        respx.get("https://graph.facebook.com/v27.0/me/businesses").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
            res = await c.post(
                "/api/studio/accounts/sync-fb-pages", headers={"X-Autoposter": "1"}
            )
            assert res.status_code == 200
            data = res.json()
            assert data["total_synced"] == 2
            assert data["newly_added"] == 1
            assert data["added_names"] == ["Brand New Page 11"]

    accs = {a.external_id: a for a in repo.list_accounts(db_path, Platform.FACEBOOK)}
    assert "PG_NEW_11" in accs
    assert accs["PG_OLD"].is_default is True  # Default preserved!
    assert accs["PG_NEW_11"].is_default is False


async def test_telegram_rich_message_includes_all_platforms_links_and_emojis(
    make_settings: Any, tmp_path: Path
) -> None:
    from autoposter.core.models import JobStatus, PostSource, Privacy
    from autoposter.notify.telegram import _build_rich_text

    settings: Settings = make_settings(allowed_hosts="127.0.0.1,localhost")
    initialize_database(settings)
    db_path = data_paths(settings.resolved_data_dir).db_path
    now = "2026-12-26T00:00:00Z"

    yt = repo.upsert_account(
        db_path,
        platform=Platform.YOUTUBE,
        external_id="UC_TG",
        display_name="Chomlak YT",
        now_utc=now,
    )
    fb = repo.upsert_account(
        db_path,
        platform=Platform.FACEBOOK,
        external_id="PG_TG",
        display_name="Twenty4",
        now_utc=now,
    )
    v = tmp_path / "tg.mp4"
    v.write_bytes(b"x" * 2048)
    repo.create_post_with_targets(
        db_path,
        post_id="p-tg-rich",
        idempotency_key="k-tg-rich",
        source=PostSource.UI,
        video_path=str(v),
        video_sha256="a" * 64,
        video_size=v.stat().st_size,
        thumbnail_path=None,
        title="វីដេអូសាក Telegram",
        description="desc",
        hashtags=["Khmer", "Twenty4"],
        privacy=Privacy.PUBLIC,
        ai_generated=False,
        probe=None,
        scheduled_at=None,
        targets_spec=[
            {
                "id": "t-tg-yt",
                "platform": "youtube",
                "account_ext": yt.external_id,
                "adapter": "official",
                "options": {},
                "dry_run": False,
                "effective_privacy": "public",
                "status": "queued",
                "pause_reason": None,
                "event_message": "q",
                "event_data": {},
            },
            {
                "id": "t-tg-fb",
                "platform": "facebook",
                "account_ext": fb.external_id,
                "adapter": "official",
                "options": {"mode": "reel"},
                "dry_run": False,
                "effective_privacy": "PUBLISHED",
                "status": "queued",
                "pause_reason": None,
                "event_message": "q",
                "event_data": {},
            },
        ],
        now_utc=now,
    )
    repo.transition_target_status(
        db_path, "t-tg-fb", JobStatus.VALIDATING, now_utc=now, message="v"
    )
    repo.transition_target_status(db_path, "t-tg-fb", JobStatus.UPLOADING, now_utc=now, message="u")
    repo.transition_target_status(
        db_path, "t-tg-fb", JobStatus.PUBLISHED, published_at=now, now_utc=now, message="ok"
    )
    repo.update_target_result(
        db_path,
        "t-tg-fb",
        platform_post_id="1537171568303511",
        platform_url="/reel/1537171568303511/",
        published_at=now,
        now_utc=now,
    )
    tgt = repo.get_target(db_path, "t-tg-fb")
    assert tgt is not None
    text = _build_rich_text("published", "All done!", tgt, db_path=db_path)
    assert "🎉🚀" in text
    assert "វីដេអូសាក Telegram" in text
    assert "https://www.facebook.com/reel/1537171568303511/" in text
    assert "Chomlak YT" in text
    assert "Twenty4" in text
    assert "All Platforms Status" in text
    assert "#Khmer" in text


async def test_tiktok_creator_info_reports_scope_and_queries_live(make_settings: Any) -> None:
    import respx

    from autoposter.auth.token_store import InMemoryKeyProvider, TokenCipher, TokenStore

    settings: Settings = make_settings(
        allowed_hosts="127.0.0.1,localhost",
        tiktok_direct_post_enabled=True,
    )
    initialize_database(settings)
    db_path = data_paths(settings.resolved_data_dir).db_path
    store = TokenStore(db_path, TokenCipher(InMemoryKeyProvider()))
    now = "2026-12-26T00:00:00Z"

    tt = repo.upsert_account(
        db_path,
        platform=Platform.TIKTOK,
        external_id="tt_open_direct",
        display_name="Davin TT",
        make_default=True,
        now_utc=now,
    )
    # 1) Missing video.publish scope -> returns helpful re-login notice.
    store.save_token(
        account_id=tt.id,
        kind="user",
        access_token="tt-tok-draft",
        refresh_token=None,
        scopes="user.info.basic,video.upload",
        access_expires_at=None,
        refresh_expires_at=None,
        now_utc=now,
    )
    app = create_app(settings, start_background_tasks=False, token_store=store)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        r1 = await c.get("/api/studio/tiktok/creator-info")
        assert r1.status_code == 200
        assert r1.json()["has_publish_scope"] is False

    # 2) With video.publish scope -> queries TikTok creator_info/query/.
    store.save_token(
        account_id=tt.id,
        kind="user",
        access_token="tt-tok-pub",
        refresh_token=None,
        scopes="user.info.basic,video.upload,video.publish",
        access_expires_at=None,
        refresh_expires_at=None,
        now_utc=now,
    )
    with respx.mock:
        respx.post("https://open.tiktokapis.com/v2/post/publish/creator_info/query/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "error": {"code": "ok"},
                    "data": {
                        "creator_nickname": "DavinCreator",
                        "max_video_post_duration_sec": 600,
                        "privacy_level_options": ["PUBLIC_TO_EVERYONE", "SELF_ONLY"],
                        "comment_disabled": False,
                        "duet_disabled": True,
                        "stitch_disabled": False,
                    },
                },
            )
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
            r2 = await c.get("/api/studio/tiktok/creator-info")
            assert r2.status_code == 200
            body = r2.json()
            assert body["has_publish_scope"] is True
            assert body["creator_info"]["creator_nickname"] == "DavinCreator"
            assert body["creator_info"]["duet_disabled"] is True


async def test_native_picker_and_cross_folder_move_to_posted(
    make_settings: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    from autoposter.core.service import maybe_move_post_to_posted
    from autoposter.web import studio_routes

    settings: Settings = make_settings(allowed_hosts="127.0.0.1,localhost")
    initialize_database(settings)
    db_path = data_paths(settings.resolved_data_dir).db_path
    now = "2026-12-26T09:00:00Z"

    vid_dir = tmp_path / "videos"
    cap_dir = tmp_path / "captions"
    vid_dir.mkdir()
    cap_dir.mkdir()
    vid_path = vid_dir / "ep_khmer_01.mp4"
    vid_path.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")
    sidecar_txt = vid_dir / "ep_khmer_01.txt"
    sidecar_txt.write_text(
        "\ufeffរឿងខ្លីភាគ ១ #Khmer\n--- Pinned Comment ---\nចុច Follow!",
        encoding="utf-8",
    )
    external_txt = cap_dir / "custom_caption.txt"
    external_txt.write_text(
        "Caption ផ្សេងនៅ folder ផ្សេង #Automation",
        encoding="utf-8",
    )

    # 1) Test /api/studio/pick-file for both video (auto-caption) and txt.
    monkeypatch.setattr(studio_routes, "_open_native_dialog", lambda kind, init_dir: str(vid_path))
    app = create_app(settings, start_background_tasks=False)
    transport = httpx.ASGITransport(app=app)
    hdr = {"X-Autoposter": "1"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as c:
        rv = await c.post("/api/studio/pick-file", headers=hdr, json={"kind": "video"})
        assert rv.status_code == 200
        rv_json = rv.json()
        assert rv_json["path"] == str(vid_path)
        assert rv_json["auto_caption"]["path"] == str(sidecar_txt)
        assert rv_json["auto_caption"]["first_comment"] == "ចុច Follow!"

        monkeypatch.setattr(
            studio_routes, "_open_native_dialog", lambda kind, init_dir: str(external_txt)
        )
        rt = await c.post("/api/studio/pick-file", headers=hdr, json={"kind": "txt"})
        assert rt.status_code == 200
        assert rt.json()["path"] == str(external_txt)
        assert "Automation" in rt.json()["hashtags"]

    # 2) Queue post with separate caption_path in captions/, mark published, verify BOTH move!
    fb_acc = repo.upsert_account(
        db_path,
        platform=Platform.FACEBOOK,
        external_id="999001",
        display_name="Move Test Page",
        make_default=True,
        now_utc=now,
    )
    assert fb_acc.id > 0
    post_id = "move-test-post-1"
    target_id = "move-test-target-1"
    repo.create_post_with_targets(
        db_path,
        post_id=post_id,
        idempotency_key="idem-move-test-001",
        source=PostSource.UI,
        video_path=str(vid_path),
        video_sha256="a" * 64,
        video_size=vid_path.stat().st_size,
        thumbnail_path=None,
        title="Move Test",
        description="desc",
        hashtags=["khmer"],
        privacy=Privacy.PRIVATE,
        ai_generated=False,
        probe=None,
        scheduled_at=None,
        targets_spec=[
            {
                "id": target_id,
                "platform": Platform.FACEBOOK,
                "account_ext": fb_acc.external_id,
                "options": {"mode": "reel", "caption_path": str(external_txt)},
                "effective_privacy": "DRAFT",
                "status": JobStatus.QUEUED,
                "pause_reason": None,
                "dry_run": False,
                "event_message": "Queued for move test",
            }
        ],
        now_utc=now,
    )
    repo.transition_target_status(
        db_path, target_id, to_status=JobStatus.VALIDATING, message="validating", now_utc=now
    )
    repo.transition_target_status(
        db_path, target_id, to_status=JobStatus.UPLOADING, message="uploading", now_utc=now
    )
    repo.transition_target_status(
        db_path,
        target_id,
        to_status=JobStatus.PUBLISHED,
        message="Published for move test",
        published_at=now,
        now_utc=now,
    )

    moved = maybe_move_post_to_posted(db_path, post_id, now_utc=now)
    assert moved is not None
    # Video and matching sidecar .txt moved out of videos/ -> videos/Posted/
    assert not vid_path.exists()
    assert (vid_dir / "Posted" / "ep_khmer_01.mp4").is_file()
    assert not sidecar_txt.exists()
    assert (vid_dir / "Posted" / "ep_khmer_01.txt").is_file()
    # Separate external caption .txt moved out of captions/ -> captions/Posted/
    assert not external_txt.exists()
    assert (cap_dir / "Posted" / "custom_caption.txt").is_file()
