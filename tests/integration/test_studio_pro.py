"""Tests covering Studio Pro tools (#1-#28) and >10 Facebook Pages scalability."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from autoposter.config import Settings
from autoposter.core.models import AccountStatus, Platform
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
