"""FastAPI router providing all Studio Pro Creator tools (#1-#28 + 10+/100+ FB Pages)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from autoposter.auth.token_store import TokenStore
from autoposter.config import Settings
from autoposter.core.media_studio import (
    extract_video_frame,
    optimize_video_for_upload,
    probe_preflight,
)
from autoposter.core.models import JobStatus, Platform, PostSource
from autoposter.core.schedule import Clock, format_utc
from autoposter.core.service import ValidationFailureError, add_post_from_sidecar
from autoposter.core.studio_utils import (
    build_csv_report,
    compute_next_slot,
    detect_disk_cleanup_candidates,
    expand_spintax,
    parse_caption_txt,
    scan_batch_folder,
    suggest_caption_with_ai,
    vary_hashtags,
)
from autoposter.db import repo, repo_studio
from autoposter.db.connection import read_connection, write_transaction
from autoposter.media.probe import ProbeError
from autoposter.notify.base import MultiNotifier, Notifier
from autoposter.notify.console import ConsoleNotifier
from autoposter.notify.telegram import TelegramNotifier
from autoposter.notify.toast import WindowsToastNotifier
from autoposter.paths import ascii_temp_name, data_paths
from autoposter.uploaders.youtube import YouTubeUploader

_SAFE_MEDIA_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".jpg", ".jpeg", ".png", ".webp"}


class ParseCaptionReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str


class SpintaxPreviewReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str
    hashtags: list[str] = Field(default_factory=list)
    count: int = Field(default=3, ge=1, le=20)


class PageTemplateReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: int
    cta_text: str = ""
    hashtags: list[str] = Field(default_factory=list)
    first_comment_tpl: str = ""
    outro_path: str = ""
    watermark_path: str = ""
    watermark_corner: str = "bottom_right"


class PageGroupReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    account_ids: list[int] = Field(default_factory=list)


class PostingSlotReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = ""
    time_hhmm: str = Field(pattern=r"^\d{2}:\d{2}$")
    days_csv: str = "0,1,2,3,4,5,6"
    enabled: bool = True


class CommentTemplateReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    body: str = Field(min_length=1, max_length=2200)


class DelayedCommentReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: int
    platform_post_id: str = Field(min_length=1)
    comment_text: str = Field(min_length=1, max_length=2200)
    run_at: str = Field(min_length=10)
    target_id: str | None = None


class BatchScanReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    folder_path: str = Field(min_length=1)


class BatchQueueItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    video_path: str = Field(min_length=1)
    title: str = Field(min_length=1)
    description: str = ""
    hashtags: list[str] = Field(default_factory=list)
    first_comment: str = ""
    caption_filename: str = ""
    thumbnail_path: str = ""
    scheduled_at: str | None = None


class BatchQueueReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[BatchQueueItem] = Field(min_length=1)
    privacy: str = "private"
    youtube_enabled: bool = False
    youtube_made_for_kids: bool | None = False
    facebook_page_ids: list[str] = Field(default_factory=list)
    facebook_mode: str = "reel"
    tiktok_enabled: bool = False
    use_spintax: bool = True
    auto_slots: bool = False


class PreflightReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    video_path: str = Field(min_length=1)


class ExtractFrameReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    video_path: str = Field(min_length=1)
    timestamp_sec: float = Field(default=1.0, ge=0.0, le=36000.0)


class OptimizeReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    video_path: str = Field(min_length=1)
    max_height: int = Field(default=1080, ge=480, le=2160)
    crf: int = Field(default=23, ge=18, le=32)
    account_id_for_branding: int | None = None
    watermark_path: str = ""
    watermark_corner: str = "bottom_right"
    outro_path: str = ""


class RescheduleReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scheduled_at: str | None = None


class AiConfigReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = "offline"
    model: str | None = None
    endpoint: str | None = None
    api_key: str | None = None


class AiSuggestReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: str = Field(min_length=1)
    page_name: str = ""


class RuntimePatchReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    queue_paused: bool | None = None
    upload_limit_mbps: float | None = Field(default=None, ge=0.0, le=1000.0)
    night_mode_enabled: bool | None = None
    night_start_hhmm: str | None = None
    night_end_hhmm: str | None = None
    stagger_minutes: int | None = Field(default=None, ge=0, le=180)
    posted_retention_days: int | None = Field(default=None, ge=1, le=3650)
    hide_placeholders: bool | None = None
    confirm_public_post: bool | None = None
    auto_daily_backup: bool | None = None
    notify_on_publish: bool | None = None
    notify_on_fail: bool | None = None
    auto_cleanup_posted: bool | None = None


class RestoreBackupReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    backup_name: str = Field(min_length=1)


class CleanupPostedReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    retention_days: int | None = Field(default=None, ge=1, le=3650)


class ManualFbPageReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    page_access_token: str = Field(min_length=10)


class NotifyTestReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = "DAVIN Autoposter notification test OK!"


class TelegramConfigReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot_token: str | None = None
    chat_id: str | None = None


class TelegramDetectReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bot_token: str | None = None


class PickFileReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["video", "txt", "image", "folder"] = "video"
    initial_dir: str = ""


def _open_native_dialog(kind: str, initial_dir: str) -> str | None:
    """Open a native OS file/folder picker in a short-lived subprocess (keeps real path)."""
    script = r"""
import json, sys
import tkinter as tk
from tkinter import filedialog
kind, init_dir = sys.argv[1], sys.argv[2]
root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
try:
    if kind == "folder":
        res = filedialog.askdirectory(initialdir=init_dir or None, title="Select Folder")
    elif kind == "txt":
        res = filedialog.askopenfilename(
            initialdir=init_dir or None,
            title="Select Caption (.txt)",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
    elif kind == "image":
        res = filedialog.askopenfilename(
            initialdir=init_dir or None,
            title="Select Image",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.webp"), ("All files", "*.*")],
        )
    else:
        res = filedialog.askopenfilename(
            initialdir=init_dir or None,
            title="Select Video (Auto-Move to Posted/)",
            filetypes=[("Videos", "*.mp4 *.mov *.mkv *.webm *.m4v"), ("All files", "*.*")],
        )
    print(json.dumps({"path": res or ""}, ensure_ascii=True))
finally:
    root.destroy()
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, kind, initial_dir],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "File picker failed").strip()[:240])
    out = (proc.stdout or "").strip().splitlines()
    if not out:
        return None
    data = json.loads(out[-1])
    picked = str(data.get("path") or "").strip()
    return picked or None


def build_studio_router(
    *,
    cfg: Settings,
    db_path: Path,
    store: TokenStore,
    active_clock: Clock,
    hub: Any,
    uploaders: dict[Platform, Any],
) -> APIRouter:
    router = APIRouter(prefix="/api/studio", tags=["studio"])
    paths = data_paths(cfg.resolved_data_dir)
    frames_dir = paths.root / "thumbs"
    opt_dir = paths.root / "optimized"

    def _safe_existing_file(raw_path: str) -> Path:
        p = Path(raw_path.strip())
        if not p.is_file() or p.suffix.lower() not in _SAFE_MEDIA_EXTS:
            raise HTTPException(status_code=400, detail=f"Invalid media file path: {raw_path}")
        return p

    # --- #1 Smart .txt Caption Parser ---
    @router.post("/parse-caption")
    async def api_parse_caption(body: ParseCaptionReq) -> dict[str, Any]:
        return parse_caption_txt(body.text)

    # --- #15 Spintax Preview ---
    @router.post("/spintax/preview")
    async def api_spintax_preview(body: SpintaxPreviewReq) -> dict[str, Any]:
        samples = [
            {
                "page_index": i + 1,
                "text": expand_spintax(body.text, seed_index=i),
                "hashtags": vary_hashtags(body.hashtags, seed_index=i),
            }
            for i in range(body.count)
        ]
        return {"samples": samples}

    # --- #2, #19, #25 Page Templates (+ Watermark & Outro config) ---
    @router.get("/templates")
    async def api_list_templates() -> dict[str, Any]:
        return {"templates": repo_studio.list_page_templates(db_path)}

    @router.put("/templates")
    async def api_upsert_template(body: PageTemplateReq) -> dict[str, Any]:
        tpl = repo_studio.upsert_page_template(
            db_path,
            account_id=body.account_id,
            cta_text=body.cta_text,
            hashtags=body.hashtags,
            first_comment_tpl=body.first_comment_tpl,
            outro_path=body.outro_path.strip(),
            watermark_path=body.watermark_path.strip(),
            watermark_corner=body.watermark_corner,
            now_utc=format_utc(active_clock.now()),
        )
        return {"template": tpl}

    @router.delete("/templates/{account_id}")
    async def api_delete_template(account_id: int) -> dict[str, bool]:
        return {"deleted": repo_studio.delete_page_template(db_path, account_id)}

    # --- #22 Page Groups / Bundles (ideal for 10+ / 100+ Pages!) ---
    @router.get("/groups")
    async def api_list_groups() -> dict[str, Any]:
        return {"groups": repo_studio.list_page_groups(db_path)}

    @router.post("/groups")
    async def api_upsert_group(body: PageGroupReq) -> dict[str, Any]:
        grp = repo_studio.upsert_page_group(
            db_path,
            name=body.name,
            account_ids=body.account_ids,
            now_utc=format_utc(active_clock.now()),
        )
        return {"group": grp}

    @router.delete("/groups/{group_id}")
    async def api_delete_group(group_id: int) -> dict[str, bool]:
        return {"deleted": repo_studio.delete_page_group(db_path, group_id)}

    # --- #10 Posting Slots / Next Slot ---
    @router.get("/slots")
    async def api_list_slots() -> dict[str, Any]:
        return {"slots": repo_studio.list_posting_slots(db_path)}

    @router.post("/slots")
    async def api_add_slot(body: PostingSlotReq) -> dict[str, Any]:
        slot = repo_studio.add_posting_slot(
            db_path,
            label=body.label,
            time_hhmm=body.time_hhmm,
            days_csv=body.days_csv,
            enabled=body.enabled,
        )
        return {"slot": slot}

    @router.delete("/slots/{slot_id}")
    async def api_delete_slot(slot_id: int) -> dict[str, bool]:
        return {"deleted": repo_studio.delete_posting_slot(db_path, slot_id)}

    @router.post("/slots/next")
    async def api_next_slot() -> dict[str, Any]:
        slots = repo_studio.list_posting_slots(db_path)
        with read_connection(db_path) as conn:
            rows = conn.execute(
                "SELECT scheduled_at FROM posts WHERE scheduled_at IS NOT NULL"
            ).fetchall()
        occupied = {str(r["scheduled_at"]) for r in rows}
        nxt = compute_next_slot(
            slots,
            occupied,
            now_utc=active_clock.now(),
            tz_name=cfg.display_tz,
        )
        return {"next_slot": nxt}

    # --- #5 Archive / Unarchive Published Posts ---
    @router.get("/archived")
    async def api_list_archived() -> dict[str, Any]:
        return {"post_ids": sorted(repo_studio.list_archived_post_ids(db_path))}

    @router.post("/posts/{post_id}/archive")
    async def api_archive_post(post_id: str) -> dict[str, Any]:
        repo_studio.set_post_archived(
            db_path, post_id, archived=True, now_utc=format_utc(active_clock.now())
        )
        await hub.publish("queue_updated", {"archived_post_id": post_id})
        return {"post_id": post_id, "archived": True}

    @router.post("/posts/{post_id}/unarchive")
    async def api_unarchive_post(post_id: str) -> dict[str, Any]:
        repo_studio.set_post_archived(
            db_path, post_id, archived=False, now_utc=format_utc(active_clock.now())
        )
        await hub.publish("queue_updated", {"unarchived_post_id": post_id})
        return {"post_id": post_id, "archived": False}

    # --- #16 Drag & Drop Calendar Reschedule ---
    @router.post("/posts/{post_id}/reschedule")
    async def api_reschedule_post(post_id: str, body: RescheduleReq) -> dict[str, Any]:
        now_utc = format_utc(active_clock.now())
        with write_transaction(db_path) as conn:
            cur = conn.execute(
                "UPDATE posts SET scheduled_at = ?, updated_at = ? WHERE id = ?",
                (body.scheduled_at or None, now_utc, post_id),
            )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Post not found.")
        await hub.publish("queue_updated", {"rescheduled_post_id": post_id})
        return {"post_id": post_id, "scheduled_at": body.scheduled_at}

    # --- #9 Batch Folder Import ---
    @router.post("/batch-folder/scan")
    async def api_batch_scan(body: BatchScanReq) -> dict[str, Any]:
        try:
            items = scan_batch_folder(Path(body.folder_path.strip()))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"items": items, "count": len(items)}

    @router.post("/batch-folder/queue")
    async def api_batch_queue(body: BatchQueueReq) -> dict[str, Any]:
        created: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        slots = repo_studio.list_posting_slots(db_path) if body.auto_slots else []
        with read_connection(db_path) as conn:
            occupied = {
                str(r["scheduled_at"])
                for r in conn.execute(
                    "SELECT scheduled_at FROM posts WHERE scheduled_at IS NOT NULL"
                ).fetchall()
            }
        now_utc = format_utc(active_clock.now())
        for idx, item in enumerate(body.items):
            sched = item.scheduled_at or None
            if body.auto_slots and not sched and slots:
                nxt = compute_next_slot(
                    slots, occupied, now_utc=active_clock.now(), tz_name=cfg.display_tz
                )
                if nxt:
                    sched = nxt
                    occupied.add(nxt)
            if sched and ("+" not in sched[10:] and not sched.endswith("Z")):
                from zoneinfo import ZoneInfo

                sched_dt = datetime.fromisoformat(sched).replace(tzinfo=ZoneInfo(cfg.display_tz))
                sched = sched_dt.isoformat()
            desc = (
                expand_spintax(item.description, seed_index=idx)
                if body.use_spintax
                else item.description
            )
            tags = (
                vary_hashtags(item.hashtags, seed_index=idx)
                if body.use_spintax
                else item.hashtags
            )
            targets: dict[str, Any] = {}
            if body.youtube_enabled:
                targets["youtube"] = {"made_for_kids": bool(body.youtube_made_for_kids)}
            if body.facebook_page_ids:
                fb_obj: dict[str, Any] = {
                    "account": body.facebook_page_ids[0],
                    "mode": body.facebook_mode,
                }
                if item.first_comment:
                    fb_obj["first_comment"] = item.first_comment
                targets["facebook"] = fb_obj
            if body.tiktok_enabled:
                targets["tiktok"] = {"mode": "draft"}
            if not targets:
                errors.append({"index": idx, "error": "Select at least one platform/Page."})
                continue
            sidecar: dict[str, Any] = {
                "schema_version": 1,
                "title": item.title,
                "description": desc,
                "hashtags": tags,
                "privacy": body.privacy,
                "scheduled_at": sched,
                "thumbnail": Path(item.thumbnail_path).name if item.thumbnail_path else None,
                "targets": targets,
            }
            temp_meta = paths.diagnostics_dir / ascii_temp_name("batch-folder", ".json")
            try:
                temp_meta.write_text(json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")
                res = await add_post_from_sidecar(
                    cfg, Path(item.video_path), temp_meta, source=PostSource.UI, clock=active_clock
                )
                assert res.post_detail is not None
                if item.caption_filename:
                    cname = Path(item.caption_filename).name
                    for tgt in res.post_detail.targets:
                        opts = dict(tgt.options)
                        opts["caption_filename"] = cname
                        repo.update_target_options(db_path, tgt.id, opts, now_utc=now_utc)
                # Attach extra FB Pages onto the SAME post_id (supports 10+ / 100+ Pages!)
                first_fb = next(
                    (t for t in res.post_detail.targets if t.platform == Platform.FACEBOOK), None
                )
                for p_idx, page_id in enumerate(body.facebook_page_ids[1:], start=1):
                    p_desc = (
                        expand_spintax(item.description, seed_index=idx + p_idx)
                        if body.use_spintax
                        else item.description
                    )
                    p_tags = (
                        vary_hashtags(item.hashtags, seed_index=idx + p_idx)
                        if body.use_spintax
                        else item.hashtags
                    )
                    e_opts: dict[str, Any] = {
                        "mode": body.facebook_mode,
                        "title": item.title,
                        "description": p_desc,
                        "hashtags": p_tags,
                    }
                    if item.first_comment:
                        e_opts["first_comment"] = item.first_comment
                    if item.caption_filename:
                        e_opts["caption_filename"] = Path(item.caption_filename).name
                    repo.add_facebook_target_to_post(
                        db_path,
                        post_id=res.post_detail.post.id,
                        target_id=str(uuid4()),
                        page_external_id=page_id,
                        options=e_opts,
                        effective_privacy=(
                            (first_fb.effective_privacy if first_fb else "DRAFT") or "DRAFT"
                        ),
                        dry_run=first_fb.dry_run if first_fb else cfg.dry_run,
                        status=first_fb.status if first_fb else JobStatus.QUEUED,
                        now_utc=now_utc,
                        event_message=f"Batch folder queued for FB Page {page_id}.",
                    )
                created.append({"post_id": res.post_detail.post.id, "title": item.title})
            except (ValidationFailureError, ProbeError, ValueError, FileNotFoundError) as exc:
                errors.append({"index": idx, "video_path": item.video_path, "error": str(exc)})
            finally:
                temp_meta.unlink(missing_ok=True)
        await hub.publish("queue_updated", {"batch_folder": len(created)})
        return {"created": created, "errors": errors}

    # --- #11 Smart Compress / #19 Watermark / #25 Outro Bumper ---
    @router.post("/media/preflight")
    async def api_media_preflight(body: PreflightReq) -> dict[str, Any]:
        vp = _safe_existing_file(body.video_path)
        try:
            return await probe_preflight(vp, ffprobe_override=cfg.ffprobe_path)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/media/stream")
    async def api_media_stream(path: str = Query(min_length=1)) -> FileResponse:
        vp = _safe_existing_file(path)
        return FileResponse(vp)

    @router.post("/media/extract-frame")
    async def api_extract_frame(body: ExtractFrameReq) -> dict[str, Any]:
        vp = _safe_existing_file(body.video_path)
        frames_dir.mkdir(parents=True, exist_ok=True)
        out_jpg = frames_dir / ascii_temp_name("thumb", ".jpg")
        try:
            await extract_video_frame(
                vp, out_jpg, timestamp_sec=body.timestamp_sec, ffmpeg_override=cfg.ffmpeg_path
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "thumbnail_path": str(out_jpg),
            "preview_url": f"/api/studio/media/thumb/{out_jpg.name}",
        }

    @router.get("/media/thumb/{name}")
    async def api_get_thumb(name: str) -> FileResponse:
        safe_name = Path(name).name
        target = frames_dir / safe_name
        if not target.is_file():
            raise HTTPException(status_code=404, detail="Thumbnail not found.")
        return FileResponse(target, media_type="image/jpeg")

    @router.post("/media/optimize")
    async def api_optimize_video(body: OptimizeReq) -> dict[str, Any]:
        vp = _safe_existing_file(body.video_path)
        wm_path = Path(body.watermark_path.strip()) if body.watermark_path.strip() else None
        wm_corner = body.watermark_corner
        outro_path = Path(body.outro_path.strip()) if body.outro_path.strip() else None
        if body.account_id_for_branding:
            for tpl in repo_studio.list_page_templates(db_path):
                if int(tpl["account_id"]) == body.account_id_for_branding:
                    if not wm_path and tpl.get("watermark_path"):
                        wm_path = Path(str(tpl["watermark_path"]))
                        wm_corner = str(tpl.get("watermark_corner") or wm_corner)
                    if not outro_path and tpl.get("outro_path"):
                        outro_path = Path(str(tpl["outro_path"]))
                    break
        opt_dir.mkdir(parents=True, exist_ok=True)
        out_mp4 = opt_dir / ascii_temp_name("opt", ".mp4")
        try:
            return await optimize_video_for_upload(
                vp,
                out_mp4,
                max_height=body.max_height,
                crf=body.crf,
                watermark_path=wm_path,
                watermark_corner=wm_corner,
                outro_path=outro_path,
                ffmpeg_override=cfg.ffmpeg_path,
            )
        except Exception as exc:
            out_mp4.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- #17 Quotas & Upload Speed ---
    @router.get("/quotas-speed")
    async def api_quotas_speed() -> dict[str, Any]:
        from datetime import timedelta

        since_24h = format_utc(active_clock.now() - timedelta(hours=24))
        yt_used, _ = repo.query_api_usage_since(
            db_path, platform=Platform.YOUTUBE, bucket="youtube.upload", since_utc=since_24h
        )
        fb_used, _ = repo.query_api_usage_since(
            db_path, platform=Platform.FACEBOOK, bucket="facebook.reel_publish", since_utc=since_24h
        )
        avg_mbps = repo_studio.get_avg_upload_speed_mbps(db_path)
        est_800mb_min = round((800.0 / avg_mbps) / 60.0, 1) if avg_mbps > 0 else None
        return {
            "youtube_24h_uploads": yt_used,
            "youtube_soft_limit": cfg.youtube_daily_upload_soft_limit,
            "facebook_24h_reels": fb_used,
            "avg_upload_mbps": avg_mbps,
            "est_800mb_minutes": est_800mb_min,
        }

    # --- #18 Backups List & Restore ---
    @router.get("/backups")
    async def api_list_backups() -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        if paths.backups_dir.is_dir():
            for f in sorted(paths.backups_dir.glob("*.db"), reverse=True):
                items.append(
                    {
                        "name": f.name,
                        "size_kb": round(f.stat().st_size / 1024, 1),
                        "mtime": datetime.fromtimestamp(f.stat().st_mtime).strftime(
                            "%Y-%m-%d %H:%M"
                        ),
                    }
                )
        return {"backups": items}

    @router.post("/backups/restore")
    async def api_restore_backup(body: RestoreBackupReq) -> dict[str, Any]:
        safe_name = Path(body.backup_name).name
        src = paths.backups_dir / safe_name
        if not src.is_file() or src.suffix != ".db":
            raise HTTPException(status_code=404, detail="Backup file not found.")
        safety_copy = paths.backups_dir / f"pre-restore-{int(time.time())}.db"
        shutil.copy2(db_path, safety_copy)
        shutil.copy2(src, db_path)
        await hub.publish("queue_updated", {"restored": safe_name})
        return {"restored": safe_name, "safety_copy": safety_copy.name}

    # --- #20 Analytics Snapshots & Top Videos ---
    @router.get("/analytics/snapshots")
    async def api_analytics_snapshots() -> dict[str, Any]:
        with read_connection(db_path) as conn:
            top_rows = conn.execute(
                """
                SELECT p.id, p.title, t.platform, a.display_name, t.platform_url, t.published_at,
                       p.video_size
                FROM post_targets t
                JOIN posts p ON p.id = t.post_id
                JOIN accounts a ON a.id = t.account_id
                WHERE t.status = 'published'
                ORDER BY t.published_at DESC
                LIMIT 20
                """
            ).fetchall()
        return {
            "snapshots": repo_studio.list_analytics_snapshots(db_path, limit=150),
            "top_published": [dict(r) for r in top_rows],
        }

    @router.post("/analytics/snapshot-now")
    async def api_take_snapshot_now() -> dict[str, Any]:
        cache_file = paths.root / "analytics_cache.json"
        if not cache_file.is_file():
            raise HTTPException(
                status_code=400, detail="Run 'Sync Live Stats' in Analysis first."
            )
        cached = json.loads(cache_file.read_text(encoding="utf-8"))
        stats_map = cached.get("accounts") or {}
        now_utc = format_utc(active_clock.now())
        saved = 0
        for acc in repo.list_accounts(db_path):
            live = stats_map.get(str(acc.id)) or {}
            if not live or live.get("error"):
                continue
            followers = int(live.get("followers") or live.get("subscribers") or 0)
            views = int(live.get("views") or 0)
            likes = int(live.get("likes") or 0)
            repo_studio.save_analytics_snapshot(
                db_path,
                account_id=acc.id,
                platform=acc.platform.value,
                followers=followers,
                views=views,
                likes=likes,
                captured_at=now_utc,
            )
            saved += 1
        return {"saved": saved, "captured_at": now_utc}

    # --- #21 Disk Usage & Posted/ Retention Cleanup ---
    @router.get("/storage")
    async def api_storage_info(
        retention_days: int | None = Query(default=None, ge=1, le=3650),
    ) -> dict[str, Any]:
        rt = repo_studio.get_runtime_settings(db_path)
        days = retention_days if retention_days is not None else int(rt["posted_retention_days"])
        return detect_disk_cleanup_candidates(paths.root / "uploads", retention_days=days)

    @router.post("/storage/cleanup-posted")
    async def api_cleanup_posted(body: CleanupPostedReq) -> dict[str, Any]:
        rt = repo_studio.get_runtime_settings(db_path)
        days = (
            body.retention_days
            if body.retention_days is not None
            else int(rt["posted_retention_days"])
        )
        info = detect_disk_cleanup_candidates(paths.root / "uploads", retention_days=days)
        removed = 0
        freed_mb = 0.0
        for cand in info["candidates"]:
            p = Path(str(cand["path"]))
            if p.is_file() and p.parent.name == "Posted":
                p.unlink(missing_ok=True)
                removed += 1
                freed_mb += float(cand["size_mb"])
        return {"removed": removed, "freed_mb": round(freed_mb, 1)}

    # --- #23 AI Caption Helper (write-only API key!) ---
    @router.get("/ai-config")
    async def api_get_ai_config() -> dict[str, Any]:
        return repo_studio.get_ai_config(db_path, include_secret=False)

    @router.put("/ai-config")
    async def api_save_ai_config(body: AiConfigReq) -> dict[str, Any]:
        return repo_studio.save_ai_config(
            db_path, body.model_dump(), format_utc(active_clock.now())
        )

    @router.post("/ai/suggest")
    async def api_ai_suggest(body: AiSuggestReq) -> dict[str, Any]:
        ai_cfg = repo_studio.get_ai_config(db_path, include_secret=True)
        return await suggest_caption_with_ai(
            topic=body.topic, page_name=body.page_name, ai_cfg=ai_cfg
        )

    # --- #24 Export CSV / Excel Report ---
    @router.get("/export/csv")
    async def api_export_csv() -> Response:
        with read_connection(db_path) as conn:
            rows = conn.execute(
                """
                SELECT p.id AS post_id, p.title, t.platform, a.display_name AS account,
                       t.status, p.privacy AS requested_privacy, t.effective_privacy,
                       p.scheduled_at, t.published_at, t.platform_url,
                       ROUND(p.video_size / 1048576.0, 1) AS size_mb
                FROM post_targets t
                JOIN posts p ON p.id = t.post_id
                JOIN accounts a ON a.id = t.account_id
                ORDER BY p.created_at DESC
                """
            ).fetchall()
        data = build_csv_report(
            [dict(r) for r in rows],
            [
                "post_id",
                "title",
                "platform",
                "account",
                "status",
                "requested_privacy",
                "effective_privacy",
                "scheduled_at",
                "published_at",
                "platform_url",
                "size_mb",
            ],
        )
        return Response(
            content=data,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="davin-autoposter-report.csv"'},
        )

    # --- #26 Token & Page Health Monitor ---
    @router.get("/health")
    async def api_get_health() -> dict[str, Any]:
        return {"accounts": repo_studio.list_account_health(db_path)}

    @router.post("/health/check")
    async def api_check_health() -> dict[str, Any]:
        now_utc = format_utc(active_clock.now())
        ver = cfg.meta_graph_version or "v27.0"
        async with httpx.AsyncClient(timeout=10.0) as client:
            for acc in repo.list_accounts(db_path):
                if acc.status.value == "reauth_required" or acc.external_id == "default":
                    repo_studio.save_account_health(
                        db_path,
                        account_id=acc.id,
                        status="reauth_required",
                        detail="Placeholder / disconnected",
                        can_publish=False,
                        checked_at=now_utc,
                    )
                    continue
                if acc.platform == Platform.FACEBOOK:
                    tok = store.get_token(acc.id, kind="page")
                    if tok is None or not tok.access_token:
                        repo_studio.save_account_health(
                            db_path,
                            account_id=acc.id,
                            status="error",
                            detail="Missing Page token",
                            can_publish=False,
                            checked_at=now_utc,
                        )
                        continue
                    try:
                        r = await client.get(
                            f"https://graph.facebook.com/{ver}/{acc.external_id}",
                            params={"fields": "id,name"},
                            headers={"Authorization": f"Bearer {tok.access_token}"},
                        )
                        ok = r.status_code == 200
                        repo_studio.save_account_health(
                            db_path,
                            account_id=acc.id,
                            status="ok" if ok else "error",
                            detail="Token active" if ok else f"HTTP {r.status_code}",
                            can_publish=ok,
                            checked_at=now_utc,
                        )
                    except httpx.HTTPError as exc:
                        repo_studio.save_account_health(
                            db_path,
                            account_id=acc.id,
                            status="warn",
                            detail=str(exc)[:120],
                            can_publish=False,
                            checked_at=now_utc,
                        )
                elif acc.platform == Platform.YOUTUBE:
                    yt_u = uploaders.get(Platform.YOUTUBE)
                    try:
                        assert isinstance(yt_u, YouTubeUploader)
                        tok_str = await yt_u.get_valid_access_token(acc.id)
                        r = await client.get(
                            "https://www.googleapis.com/youtube/v3/channels",
                            params={"part": "id", "mine": "true"},
                            headers={"Authorization": f"Bearer {tok_str}"},
                        )
                        ok = r.status_code == 200
                        repo_studio.save_account_health(
                            db_path,
                            account_id=acc.id,
                            status="ok" if ok else "error",
                            detail="YouTube OAuth OK" if ok else f"HTTP {r.status_code}",
                            can_publish=ok,
                            checked_at=now_utc,
                        )
                    except Exception as exc:
                        repo_studio.save_account_health(
                            db_path,
                            account_id=acc.id,
                            status="error",
                            detail=str(exc)[:120],
                            can_publish=False,
                            checked_at=now_utc,
                        )
                else:
                    tok = store.get_token(acc.id, kind="user")
                    ok = tok is not None and bool(tok.access_token)
                    repo_studio.save_account_health(
                        db_path,
                        account_id=acc.id,
                        status="ok" if ok else "error",
                        detail="TikTok token present" if ok else "Missing token",
                        can_publish=ok,
                        checked_at=now_utc,
                    )
        return {"accounts": repo_studio.list_account_health(db_path)}

    # --- #27 Comment Templates & Delayed Comments ---
    @router.get("/comment-templates")
    async def api_list_comment_templates() -> dict[str, Any]:
        return {"templates": repo_studio.list_comment_templates(db_path)}

    @router.post("/comment-templates")
    async def api_upsert_comment_template(body: CommentTemplateReq) -> dict[str, Any]:
        tpl = repo_studio.upsert_comment_template(
            db_path,
            name=body.name,
            body=body.body,
            now_utc=format_utc(active_clock.now()),
        )
        return {"template": tpl}

    @router.delete("/comment-templates/{tpl_id}")
    async def api_delete_comment_template(tpl_id: int) -> dict[str, bool]:
        return {"deleted": repo_studio.delete_comment_template(db_path, tpl_id)}

    @router.get("/delayed-comments")
    async def api_list_delayed_comments() -> dict[str, Any]:
        return {"comments": repo_studio.list_delayed_comments(db_path)}

    @router.post("/delayed-comments")
    async def api_schedule_delayed_comment(body: DelayedCommentReq) -> dict[str, Any]:
        rec = repo_studio.schedule_delayed_comment(
            db_path,
            target_id=body.target_id,
            account_id=body.account_id,
            platform_post_id=body.platform_post_id,
            comment_text=body.comment_text,
            run_at=body.run_at,
            now_utc=format_utc(active_clock.now()),
        )
        return {"comment": rec}

    @router.delete("/delayed-comments/{comment_id}")
    async def api_delete_delayed_comment(comment_id: int) -> dict[str, bool]:
        return {"deleted": repo_studio.delete_delayed_comment(db_path, comment_id)}

    # --- #28 Runtime Control: Pause Queue / Throttle / Night Mode / Retention / Confirm Public ---
    @router.get("/runtime")
    async def api_get_runtime() -> dict[str, Any]:
        return repo_studio.get_runtime_settings(db_path)

    @router.patch("/runtime")
    async def api_patch_runtime(body: RuntimePatchReq) -> dict[str, Any]:
        updates = {k: v for k, v in body.model_dump().items() if v is not None}
        saved = repo_studio.update_runtime_settings(
            db_path, updates, format_utc(active_clock.now())
        )
        await hub.publish("settings_updated", {"runtime": True})
        return saved

    # --- #6 Telegram Bot Setup + Auto-Detect Chat ID + Test Notification ---
    def _effective_telegram() -> tuple[str, str, str]:
        tg_db = repo_studio.get_telegram_config(db_path, include_secret=True)
        db_tok = str(tg_db.get("bot_token") or "").strip()
        db_cid = str(tg_db.get("chat_id") or "").strip()
        env_tok = cfg.telegram_bot_token.get_secret_value() if cfg.telegram_bot_token else ""
        env_cid = cfg.telegram_chat_id or ""
        tok = db_tok or env_tok
        cid = db_cid or env_cid
        source = "ui" if (db_tok and db_cid) else ("env" if (env_tok and env_cid) else "none")
        return tok, cid, source

    @router.get("/telegram")
    async def api_get_telegram() -> dict[str, Any]:
        tok, cid, source = _effective_telegram()
        return {
            "configured": bool(tok and cid),
            "has_bot_token": bool(tok),
            "chat_id": cid,
            "source": source,
        }

    @router.put("/telegram")
    async def api_save_telegram(body: TelegramConfigReq) -> dict[str, Any]:
        from autoposter.logging_setup import register_secret

        if body.bot_token and body.bot_token.strip():
            register_secret(body.bot_token.strip())
        saved = repo_studio.save_telegram_config(
            db_path,
            bot_token=body.bot_token,
            chat_id=body.chat_id,
            now_utc=format_utc(active_clock.now()),
        )
        tok, cid, source = _effective_telegram()
        return {
            "configured": bool(tok and cid),
            "has_bot_token": bool(saved["has_bot_token"] or tok),
            "chat_id": cid,
            "source": source,
        }

    @router.post("/telegram/detect-chat")
    async def api_telegram_detect_chat(body: TelegramDetectReq) -> dict[str, Any]:
        from autoposter.logging_setup import register_secret

        saved_tok, _, _ = _effective_telegram()
        tok = (body.bot_token or "").strip() or saved_tok
        if not tok:
            raise HTTPException(status_code=400, detail="Enter your Bot Token first.")
        register_secret(tok)
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(f"https://api.telegram.org/bot{tok}/getUpdates")
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Telegram error: {exc}") from exc
        if resp.status_code != 200:
            raise HTTPException(
                status_code=400, detail=f"Telegram rejected token (HTTP {resp.status_code})."
            )
        results = resp.json().get("result") or []
        seen: dict[str, dict[str, str]] = {}
        for item in results:
            msg = item.get("message") or item.get("channel_post") or item.get("my_chat_member")
            if not isinstance(msg, dict):
                continue
            chat = msg.get("chat") or {}
            cid = str(chat.get("id") or "")
            if not cid:
                continue
            title = (
                str(chat.get("title") or "")
                or " ".join(
                    p for p in [str(chat.get("first_name") or ""), str(chat.get("last_name") or "")]
                    if p
                )
                or str(chat.get("username") or cid)
            )
            seen[cid] = {
                "chat_id": cid,
                "title": title,
                "username": str(chat.get("username") or ""),
                "type": str(chat.get("type") or ""),
            }
        return {"chats": list(seen.values())}

    @router.post("/notify/test")
    async def api_notify_test(body: NotifyTestReq) -> dict[str, Any]:
        tok, cid, _ = _effective_telegram()
        notifiers: list[Notifier] = [
            ConsoleNotifier(),
            WindowsToastNotifier(enabled=cfg.notify_desktop),
        ]
        tg_error: str | None = None
        if tok and cid:
            try:
                sample_target = None
                recent_posts = repo.list_posts(db_path, limit=1)
                if recent_posts and recent_posts[0].targets:
                    sample_target = recent_posts[0].targets[0]
                await TelegramNotifier(tok, cid, db_path=db_path).send(
                    "published" if sample_target is not None else "🔔✨ DAVIN Autoposter Test",
                    body.message,
                    sample_target,
                )
            except Exception as exc:
                tg_error = str(exc)[:200]
        await MultiNotifier(notifiers).send("DAVIN Autoposter", body.message)
        return {
            "sent": True,
            "desktop_enabled": cfg.notify_desktop,
            "telegram_configured": bool(tok and cid),
            "telegram_sent": bool(tok and cid and tg_error is None),
            "telegram_error": tg_error,
        }

    # --- #7 Live FB Auth Helper Status + #8 Cleanup Placeholder Accounts ---
    @router.get("/fb-live-auth/status")
    async def api_fb_live_status() -> dict[str, Any]:
        cf_found = (
            shutil.which("cloudflared") is not None
            or Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe").is_file()
        )
        return {
            "cloudflared_installed": cf_found,
            "helper_script": str(Path("scripts/auth_fb_live.bat").resolve()),
            "meta_redirect_host": cfg.meta_redirect_host or "localhost",
            "fb_pages_count": len(
                [
                    a
                    for a in repo.list_accounts(db_path, Platform.FACEBOOK)
                    if a.status.value == "connected"
                ]
            ),
        }

    @router.post("/accounts/cleanup-placeholders")
    async def api_cleanup_placeholders() -> dict[str, int]:
        res = repo_studio.cleanup_placeholder_accounts(db_path)
        await hub.publish("accounts_updated", res)
        return res

    # --- TikTok Direct Post Creator Info (Audit-ready!) ---
    @router.get("/tiktok/creator-info")
    async def api_tiktok_creator_info(account_id: int | None = None) -> dict[str, Any]:
        from autoposter.uploaders.tiktok import TikTokUploader

        tt = uploaders.get(Platform.TIKTOK)
        if not isinstance(tt, TikTokUploader):
            raise HTTPException(status_code=500, detail="TikTok uploader unavailable.")
        tt_accs = [
            a for a in repo.list_accounts(db_path, Platform.TIKTOK) if a.status.value == "connected"
        ]
        target_acc = (
            next((a for a in tt_accs if a.id == account_id), None)
            if account_id is not None
            else (
                next((a for a in tt_accs if a.is_default), None)
                or (tt_accs[0] if tt_accs else None)
            )
        )
        if target_acc is None:
            raise HTTPException(status_code=404, detail="No connected TikTok account found.")
        tok = store.get_token(target_acc.id, kind="user")
        scopes = str(tok.scopes if tok else "")
        has_pub = "video.publish" in scopes
        if not has_pub:
            return {
                "account_id": target_acc.id,
                "display_name": target_acc.display_name,
                "direct_post_enabled": cfg.tiktok_direct_post_enabled,
                "has_publish_scope": False,
                "scopes": scopes,
                "message": (
                    "Re-login TikTok once (Accounts -> + Login TikTok) "
                    "to grant video.publish scope."
                ),
            }
        try:
            info = await tt.query_creator_info(target_acc.id)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "account_id": target_acc.id,
            "display_name": target_acc.display_name,
            "direct_post_enabled": cfg.tiktok_direct_post_enabled,
            "has_publish_scope": True,
            "scopes": scopes,
            "creator_info": info,
        }

    # --- Sync Newly Created / Assigned Facebook Pages (zero re-login, 100+ Pages!) ---
    @router.post("/accounts/sync-fb-pages")
    async def api_sync_fb_pages() -> dict[str, Any]:
        from autoposter.uploaders.facebook import FacebookUploader

        fb = uploaders.get(Platform.FACEBOOK)
        if not isinstance(fb, FacebookUploader):
            raise HTTPException(status_code=500, detail="Facebook uploader unavailable.")

        fb_accs = [
            a
            for a in repo.list_accounts(db_path, Platform.FACEBOOK)
            if a.status.value == "connected"
        ]
        # Collect unique user tokens so multiple connected Facebook profiles all get synced.
        unique_tokens: list[tuple[str, str, str | None]] = []
        seen_toks: set[str] = set()
        for acc in fb_accs:
            tok = store.get_token(acc.id, kind="user")
            if tok is not None and tok.access_token and tok.access_token not in seen_toks:
                seen_toks.add(tok.access_token)
                unique_tokens.append((tok.access_token, tok.scopes, tok.access_expires_at))

        if not unique_tokens:
            raise HTTPException(
                status_code=400,
                detail="No saved Facebook user token found. Login Facebook once first.",
            )

        existing_ids = {a.external_id for a in fb_accs}
        added_names: list[str] = []
        updated_count = 0
        synced_ids: set[str] = set()
        errors: list[str] = []
        now_utc = format_utc(active_clock.now())

        for user_tok, scopes, expires_at in unique_tokens:
            try:
                pages = await fb.list_pages(user_tok, include_business=True)
            except Exception as exc:
                errors.append(str(exc)[:180])
                continue
            for page in pages:
                pid = str(page["page_id"])
                if pid in synced_ids:
                    continue
                synced_ids.add(pid)
                is_new = pid not in existing_ids
                acc = repo.upsert_account(
                    db_path,
                    platform=Platform.FACEBOOK,
                    external_id=pid,
                    display_name=str(page["name"]),
                    make_default=False,
                    now_utc=now_utc,
                )
                store.save_token(
                    account_id=acc.id,
                    kind="user",
                    access_token=user_tok,
                    refresh_token=None,
                    scopes=scopes,
                    access_expires_at=expires_at,
                    refresh_expires_at=None,
                    now_utc=now_utc,
                )
                store.save_token(
                    account_id=acc.id,
                    kind="page",
                    access_token=str(page["access_token"]),
                    refresh_token=None,
                    scopes=scopes,
                    access_expires_at=None,
                    refresh_expires_at=None,
                    now_utc=now_utc,
                )
                if is_new:
                    existing_ids.add(pid)
                    added_names.append(str(page["name"]))
                else:
                    updated_count += 1

        if not synced_ids and errors:
            raise HTTPException(status_code=400, detail="; ".join(errors))

        await hub.publish("accounts_updated", {"synced_fb_pages": len(synced_ids)})
        return {
            "total_synced": len(synced_ids),
            "newly_added": len(added_names),
            "added_names": added_names,
            "updated_count": updated_count,
            "errors": errors,
        }

    # --- Add Unlimited Extra Facebook Pages (>10 / 100+) Manually via Page Token ---
    @router.post("/accounts/add-fb-page-manual")
    async def api_add_fb_page_manual(body: ManualFbPageReq) -> dict[str, Any]:
        """Validate & attach any additional Facebook Page directly (great for 10+ / 100+ Pages)."""
        ver = cfg.meta_graph_version or "v27.0"
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                f"https://graph.facebook.com/{ver}/{body.page_id.strip()}",
                params={"fields": "id,name"},
                headers={"Authorization": f"Bearer {body.page_access_token.strip()}"},
            )
        if r.status_code != 200:
            raise HTTPException(
                status_code=400, detail=f"Meta rejected Page token (HTTP {r.status_code})."
            )
        info = r.json()
        page_id = str(info.get("id") or body.page_id.strip())
        name = str(info.get("name") or body.display_name.strip())
        now_utc = format_utc(active_clock.now())
        acc = repo.upsert_account(
            db_path,
            platform=Platform.FACEBOOK,
            external_id=page_id,
            display_name=name,
            make_default=False,
            now_utc=now_utc,
        )
        store.save_token(
            account_id=acc.id,
            kind="page",
            access_token=body.page_access_token.strip(),
            refresh_token=None,
            scopes="pages_manage_posts",
            access_expires_at=None,
            refresh_expires_at=None,
            now_utc=now_utc,
        )
        await hub.publish("accounts_updated", {"added_page": page_id})
        return {"account": acc.model_dump(mode="json")}

    # --- Native OS File/Folder Picker (preserves real path for Auto-Move to Posted/) ---
    @router.post("/pick-file")
    async def api_pick_file(body: PickFileReq) -> dict[str, Any]:
        init_dir = body.initial_dir.strip()
        if init_dir:
            p_init = Path(init_dir)
            if p_init.is_file():
                init_dir = str(p_init.parent)
            elif not p_init.is_dir():
                init_dir = ""
        try:
            picked = await asyncio.to_thread(_open_native_dialog, body.kind, init_dir)
        except Exception as exc:
            raise HTTPException(
                status_code=501, detail=f"Native picker unavailable: {exc}"
            ) from exc
        if not picked:
            return {"cancelled": True, "path": None}
        chosen = Path(picked)
        if body.kind == "txt" and chosen.is_file():
            raw = chosen.read_text(encoding="utf-8-sig", errors="replace")
            parsed = parse_caption_txt(raw)
            return {
                "cancelled": False,
                "path": str(chosen),
                "filename": chosen.name,
                **parsed,
            }
        resp: dict[str, Any] = {
            "cancelled": False,
            "path": str(chosen),
            "filename": chosen.name,
        }
        if body.kind == "video" and chosen.is_file():
            sidecar_txt = chosen.with_suffix(".txt")
            if sidecar_txt.is_file():
                raw = sidecar_txt.read_text(encoding="utf-8-sig", errors="replace")
                parsed = parse_caption_txt(raw)
                resp["auto_caption"] = {
                    "path": str(sidecar_txt),
                    "filename": sidecar_txt.name,
                    **parsed,
                }
        return resp

    # --- #10+ Keep unused os import out ---
    _ = os.name
    return router
