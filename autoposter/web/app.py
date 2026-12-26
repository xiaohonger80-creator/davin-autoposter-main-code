"""FastAPI dashboard application with SSE, watch folder, worker lifespan, and backups."""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from autoposter.auth.oauth import OAuthStateError, OAuthStateManager
from autoposter.auth.token_store import TokenStore
from autoposter.config import MissedPolicy, Settings, UiLang
from autoposter.core.models import JobStatus, Platform, PostSource, Privacy, TargetRecord
from autoposter.core.safety import is_safe_mode
from autoposter.core.schedule import Clock, SystemClock, format_utc
from autoposter.core.service import (
    ValidationFailureError,
    add_post_from_sidecar,
    cancel_job,
    create_backup,
    initialize_database,
    list_posts,
    maybe_move_post_to_posted,
    show_post,
)
from autoposter.core.worker import Worker
from autoposter.db import repo
from autoposter.hardware import detect_hardware, resolve_profile
from autoposter.i18n import SUPPORTED_LANGS, load_locale
from autoposter.inbox.watcher import InboxWatcher
from autoposter.media.probe import ProbeError
from autoposter.media.rules import (
    TIKTOK_CAPTION_MAX_UTF16_UNITS,
    YOUTUBE_DESCRIPTION_MAX_UTF8_BYTES,
    YOUTUBE_TITLE_MAX_CHARS,
    utf16_code_units,
)
from autoposter.media.stream import MIB
from autoposter.notify.base import MultiNotifier
from autoposter.notify.console import ConsoleNotifier
from autoposter.notify.telegram import TelegramNotifier
from autoposter.notify.toast import WindowsToastNotifier
from autoposter.paths import ascii_temp_name, data_paths, free_disk_mb
from autoposter.uploaders.facebook import FacebookUploader, build_facebook_auth_url
from autoposter.uploaders.registry import build_uploaders
from autoposter.uploaders.tiktok import TikTokUploader, build_tiktok_auth_url
from autoposter.uploaders.youtube import YouTubeUploader, build_youtube_auth_url
from autoposter.web.security import SecurityMiddleware

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_KEEP_BACKUPS = 10


class EventHub:
    """In-memory Server-Sent Events fan-out hub."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[str]] = set()

    def subscribe(self) -> asyncio.Queue[str]:
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=64)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
        self._subscribers.discard(queue)

    async def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        data = json.dumps({"event": event_type, "data": payload}, ensure_ascii=False)
        for queue in list(self._subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(data)


class FacebookPageOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_id: str = Field(min_length=1)
    title: str | None = None
    description: str | None = None
    hashtags: list[str] | None = None
    caption_filename: str | None = None
    caption_path: str | None = None


class PostCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    video_path: str
    thumbnail_path: str | None = None
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)
    title: str = Field(min_length=1)
    description: str = ""
    hashtags: list[str] = Field(default_factory=list)
    privacy: Privacy = Privacy.PRIVATE
    ai_generated: bool = False
    scheduled_at: str | None = None
    youtube_enabled: bool = True
    youtube_account: str | None = None
    youtube_made_for_kids: bool | None = None
    youtube_title: str | None = None
    youtube_description: str | None = None
    facebook_enabled: bool = False
    facebook_account: str | None = None
    facebook_pages: list[FacebookPageOverride] = Field(default_factory=list)
    facebook_mode: str = "reel"
    facebook_first_comment: str | None = None
    tiktok_enabled: bool = False
    tiktok_account: str | None = None
    tiktok_mode: str = "draft"
    tiktok_caption: str | None = None
    tiktok_direct_privacy_level: str | None = None
    tiktok_allow_comment: bool = False
    tiktok_allow_duet: bool = False
    tiktok_allow_stitch: bool = False
    tiktok_brand_content_toggle: bool = False
    tiktok_brand_organic_toggle: bool = False
    tiktok_direct_consent_accepted: bool = False
    caption_filename: str | None = None
    caption_path: str | None = None
    dry_run: bool = False


class OAuthStartOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    with_business: bool = True
    with_comments: bool = False
    rerequest: bool = True


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str
    live_url: str | None = None


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mark_published: bool = False


class SettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ui_lang: UiLang | None = None
    missed_policy: MissedPolicy | None = None
    move_posted_to_folder: bool | None = None
    production_mode: bool | None = None
    confirm_text: str | None = None


class ImportFbTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_token: str = Field(min_length=10)


class FacebookPagePostItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page_id: str = Field(min_length=1)
    video_path: str = Field(min_length=1)
    thumbnail_path: str | None = None
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)
    title: str = Field(min_length=1)
    description: str = ""
    hashtags: list[str] = Field(default_factory=list)
    mode: str = "reel"
    privacy: Privacy = Privacy.PRIVATE
    ai_generated: bool = False
    scheduled_at: str | None = None
    first_comment: str | None = None
    caption_filename: str | None = None
    caption_path: str | None = None


class FacebookBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[FacebookPagePostItem] = Field(min_length=1)


def _prune_old_backups(backups_dir: Path, keep: int = MAX_KEEP_BACKUPS) -> None:
    files = sorted(
        backups_dir.glob("app-backup-*.db"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for stale in files[keep:]:
        with contextlib.suppress(OSError):
            stale.unlink()


def _build_sidecar_dict(body: PostCreateRequest, thumbnail_name: str | None) -> dict[str, Any]:
    targets: dict[str, Any] = {}
    if body.youtube_enabled:
        if body.youtube_made_for_kids is None:
            raise ValidationFailureError(
                "YouTube requires an explicit 'Made for kids' choice (yes or no)."
            )
        yt: dict[str, Any] = {"made_for_kids": body.youtube_made_for_kids}
        if body.youtube_account:
            yt["account"] = body.youtube_account
        if body.youtube_title:
            yt["title"] = body.youtube_title
        if body.youtube_description is not None and body.youtube_description != "":
            yt["description"] = body.youtube_description
        targets["youtube"] = yt
    if body.facebook_enabled:
        fb: dict[str, Any] = {"mode": body.facebook_mode}
        first_page_id = (
            body.facebook_pages[0].page_id if body.facebook_pages else body.facebook_account
        )
        if first_page_id:
            fb["account"] = first_page_id
        if body.facebook_pages and body.facebook_pages[0].description:
            fb["description"] = body.facebook_pages[0].description
        if body.facebook_first_comment:
            fb["first_comment"] = body.facebook_first_comment
        targets["facebook"] = fb
    if body.tiktok_enabled:
        tt: dict[str, Any] = {"mode": body.tiktok_mode}
        if body.tiktok_account:
            tt["account"] = body.tiktok_account
        if body.tiktok_caption is not None and body.tiktok_caption != "":
            tt["caption"] = body.tiktok_caption
        if body.tiktok_mode == "direct":
            if body.tiktok_direct_privacy_level:
                tt["direct_privacy_level"] = body.tiktok_direct_privacy_level
            tt["allow_comment"] = body.tiktok_allow_comment
            tt["allow_duet"] = body.tiktok_allow_duet
            tt["allow_stitch"] = body.tiktok_allow_stitch
            tt["brand_content_toggle"] = body.tiktok_brand_content_toggle
            tt["brand_organic_toggle"] = body.tiktok_brand_organic_toggle
            tt["direct_consent_accepted"] = body.tiktok_direct_consent_accepted
        targets["tiktok"] = tt

    if not targets:
        raise ValidationFailureError("Select at least one target platform.")

    payload: dict[str, Any] = {
        "schema_version": 1,
        "title": body.title,
        "description": body.description,
        "hashtags": [h.lstrip("#").strip() for h in body.hashtags if h.strip()],
        "privacy": body.privacy.value,
        "ai_generated": body.ai_generated,
        "scheduled_at": body.scheduled_at or None,
        "thumbnail": thumbnail_name,
        "targets": targets,
    }
    if body.idempotency_key:
        payload["idempotency_key"] = body.idempotency_key
    return payload


def _read_redacted_logs(logs_dir: Path, limit: int = 200) -> list[dict[str, Any]]:
    log_file = logs_dir / "autoposter.jsonl"
    if not log_file.is_file():
        return []
    lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    entries: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            entries.append({"ts": "", "level": "INFO", "logger": "raw", "msg": line})
    return list(reversed(entries))


def create_app(
    settings: Settings | None = None,
    *,
    clock: Clock | None = None,
    start_background_tasks: bool = True,
    token_store: TokenStore | None = None,
) -> FastAPI:
    """Build the FastAPI dashboard app; lifespan starts worker and inbox watcher."""
    cfg = settings or Settings()
    active_clock = clock or SystemClock()
    paths = data_paths(cfg.resolved_data_dir)
    db_path, _ = initialize_database(cfg, clock=active_clock)
    store = token_store or TokenStore(db_path)
    hub = EventHub()
    notifier = MultiNotifier(
        [
            ConsoleNotifier(),
            WindowsToastNotifier(enabled=cfg.notify_desktop),
            TelegramNotifier(
                cfg.telegram_bot_token.get_secret_value() if cfg.telegram_bot_token else None,
                cfg.telegram_chat_id,
                db_path=db_path,
            ),
        ]
    )

    async def worker_notify(event: str, message: str, target: TargetRecord) -> None:
        from autoposter.db import repo_studio

        rt = repo_studio.get_runtime_settings(db_path)
        if event == "published" and not bool(rt.get("notify_on_publish", True)):
            await hub.publish(event, {"target_id": target.id, "status": target.status.value})
            return
        if event == "failed" and not bool(rt.get("notify_on_fail", True)):
            await hub.publish(event, {"target_id": target.id, "status": target.status.value})
            return
        tg_db = repo_studio.get_telegram_config(db_path, include_secret=True)
        tok = str(tg_db.get("bot_token") or "").strip() or (
            cfg.telegram_bot_token.get_secret_value() if cfg.telegram_bot_token else ""
        )
        cid = str(tg_db.get("chat_id") or "").strip() or (cfg.telegram_chat_id or "")
        if tok and cid:
            await MultiNotifier(
                [
                    ConsoleNotifier(),
                    WindowsToastNotifier(enabled=cfg.notify_desktop),
                    TelegramNotifier(tok, cid, db_path=db_path),
                ]
            ).send(event, message, target)
        else:
            await notifier.send(event, message, target)
        await hub.publish(event, {"target_id": target.id, "status": target.status.value})

    uploaders = build_uploaders(cfg, store, db_path, clock=active_clock)
    oauth_states = OAuthStateManager(clock=active_clock)
    oauth_meta: dict[str, dict[str, bool]] = {}
    worker = Worker(
        cfg,
        db_path,
        lock_path=paths.lock_path,
        token_store=store,
        uploaders=uploaders,
        clock=active_clock,
        notifier=worker_notify,
    )
    watcher = InboxWatcher(cfg, db_path, clock=active_clock)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        tasks: list[asyncio.Task[None]] = []
        if start_background_tasks:
            tasks.append(asyncio.create_task(worker.run_forever()))
            tasks.append(asyncio.create_task(watcher.run_forever()))
        try:
            yield
        finally:
            worker.request_stop()
            watcher.request_stop()
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(title="Autoposter Dashboard", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(SecurityMiddleware, settings=cfg)
    app.state.settings = cfg
    app.state.db_path = db_path
    app.state.hub = hub
    app.state.token_store = store
    app.state.uploaders = uploaders

    from autoposter.db import repo_studio
    from autoposter.web.studio_routes import build_studio_router

    repo_studio.ensure_studio_tables(db_path)
    app.include_router(
        build_studio_router(
            cfg=cfg,
            db_path=db_path,
            store=store,
            active_clock=active_clock,
            hub=hub,
            uploaders=uploaders,
        )
    )

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "index.html",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    @app.get("/api/i18n/{lang}")
    async def get_i18n(lang: str) -> dict[str, str]:
        selected = lang if lang in SUPPORTED_LANGS else "en"
        return load_locale(selected)

    @app.get("/api/state")
    async def get_state() -> dict[str, Any]:
        prod_mode = bool(repo.get_setting(db_path, "production_mode", False))
        ui_lang = str(repo.get_setting(db_path, "ui_lang", cfg.ui_lang.value))
        missed_policy = str(repo.get_setting(db_path, "missed_policy", cfg.missed_policy.value))
        move_posted = bool(repo.get_setting(db_path, "move_posted_to_folder", True))
        hw = detect_hardware()
        profile = resolve_profile(cfg, hw)
        return {
            "safe_mode": is_safe_mode(cfg, production_mode_setting=prod_mode),
            "safe_mode_lock": cfg.safe_mode_lock,
            "production_mode": prod_mode,
            "dry_run": cfg.dry_run,
            "ui_lang": ui_lang,
            "display_tz": cfg.display_tz,
            "missed_policy": missed_policy,
            "move_posted_to_folder": move_posted,
            "profile": {
                "name": profile.name,
                "max_concurrent_uploads": profile.max_concurrent_uploads,
                "chunk_size_mb": profile.chunk_size_mb,
                "ffmpeg_mode": profile.ffmpeg_mode.value,
                "ram_gib": round(hw.ram_gib, 1),
                "cores": hw.cores_for_classification,
            },
            "limits": {
                "yt_title_max_chars": YOUTUBE_TITLE_MAX_CHARS,
                "yt_desc_max_bytes": YOUTUBE_DESCRIPTION_MAX_UTF8_BYTES,
                "tt_caption_max_utf16": TIKTOK_CAPTION_MAX_UTF16_UNITS,
            },
        }

    @app.get("/api/events")
    async def stream_events(request: Request) -> StreamingResponse:
        queue = hub.subscribe()

        async def event_gen() -> AsyncIterator[str]:
            try:
                yield "data: {\"event\": \"connected\"}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"data: {msg}\n\n"
                    except TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                hub.unsubscribe(queue)

        return StreamingResponse(event_gen(), media_type="text/event-stream")

    @app.get("/api/posts")
    async def api_list_posts(
        status: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=1000),
    ) -> dict[str, Any]:
        status_enum = JobStatus(status) if status else None
        items = list_posts(cfg, status=status_enum, limit=limit)
        accounts_map = {a.id: a.display_name for a in repo.list_accounts(db_path)}
        post_titles: dict[str, tuple[str, int]] = {
            item.post.id: (item.post.title, item.post.video_size) for item in items
        }
        action_needed = repo.list_targets_with_status(
            db_path, (JobStatus.PAUSED_USER_ACTION, JobStatus.NEEDS_REVIEW)
        )
        action_payload: list[dict[str, Any]] = []
        for t in action_needed:
            row = t.model_dump(mode="json")
            if t.post_id in post_titles:
                row["post_title"] = post_titles[t.post_id][0]
            else:
                detail = repo.get_post_detail(db_path, t.post_id)
                row["post_title"] = detail.post.title if detail else t.post_id
            row["account_name"] = accounts_map.get(t.account_id, str(t.account_id))
            action_payload.append(row)

        posts_payload: list[dict[str, Any]] = []
        for item in items:
            dumped = item.model_dump(mode="json")
            for t_obj in dumped["targets"]:
                t_obj["account_name"] = accounts_map.get(
                    int(t_obj["account_id"]), str(t_obj["account_id"])
                )
            posts_payload.append(dumped)

        return {
            "posts": posts_payload,
            "action_needed": action_payload,
        }

    @app.get("/api/posts/{identifier}")
    async def api_show_post(identifier: str) -> dict[str, Any]:
        detail = show_post(cfg, identifier)
        if detail is None:
            raise HTTPException(status_code=404, detail="Post not found.")
        return detail.model_dump(mode="json")

    @app.post("/api/posts/preview")
    async def api_preview_post(body: PostCreateRequest) -> dict[str, Any]:
        video_path = Path(body.video_path)
        thumb_name: str | None = None
        if body.thumbnail_path:
            thumb_name = Path(body.thumbnail_path).name
        try:
            sidecar_dict = _build_sidecar_dict(body, thumb_name)
            temp_meta = paths.diagnostics_dir / ascii_temp_name("preview", ".json")
            temp_meta.write_text(json.dumps(sidecar_dict, ensure_ascii=False), encoding="utf-8")
            try:
                result = await add_post_from_sidecar(
                    cfg,
                    video_path,
                    temp_meta,
                    source=PostSource.UI,
                    dry_run=True,
                    clock=active_clock,
                )
            finally:
                temp_meta.unlink(missing_ok=True)
        except (ValidationFailureError, ProbeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        yt_desc = body.youtube_description or body.description
        tt_cap = body.tiktok_caption or body.title
        return {
            "plans": [p.model_dump(mode="json") for p in result.plans],
            "counters": {
                "yt_title_chars": len(body.youtube_title or body.title),
                "yt_desc_bytes": len(yt_desc.encode("utf-8")),
                "yt_desc_chars": len(yt_desc),
                "tt_caption_utf16": utf16_code_units(tt_cap),
            },
        }

    @app.post("/api/posts")
    async def api_create_post(body: PostCreateRequest) -> JSONResponse:
        video_path = Path(body.video_path)
        thumb_name = Path(body.thumbnail_path).name if body.thumbnail_path else None
        try:
            sidecar_dict = _build_sidecar_dict(body, thumb_name)
            temp_meta = paths.diagnostics_dir / ascii_temp_name("ui-meta", ".json")
            temp_meta.write_text(json.dumps(sidecar_dict, ensure_ascii=False), encoding="utf-8")
            try:
                result = await add_post_from_sidecar(
                    cfg,
                    video_path,
                    temp_meta,
                    source=PostSource.UI,
                    dry_run=body.dry_run,
                    clock=active_clock,
                )
            finally:
                temp_meta.unlink(missing_ok=True)
        except (ValidationFailureError, ProbeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        await hub.publish("queue_updated", {"dry_run": result.dry_run})
        if result.post_detail is None:
            plans_json = [p.model_dump(mode="json") for p in result.plans]
            return JSONResponse({"dry_run": True, "plans": plans_json})
        if body.caption_filename or body.caption_path:
            now_utc = format_utc(active_clock.now())
            cap_name = (
                Path(body.caption_filename.strip()).name if body.caption_filename else ""
            )
            cap_full = body.caption_path.strip() if body.caption_path else ""
            if cap_name.lower().endswith(".txt") or cap_full.lower().endswith(".txt"):
                for target in result.post_detail.targets:
                    opts = dict(target.options)
                    if cap_name.lower().endswith(".txt"):
                        opts["caption_filename"] = cap_name
                    if cap_full.lower().endswith(".txt"):
                        opts["caption_path"] = cap_full
                    repo.update_target_options(db_path, target.id, opts, now_utc=now_utc)
        # Apply per-page overrides for the first FB Page and attach extra shared-video FB Pages
        # onto the SAME post_id so duplicate_warning never pauses multi-Page shared posts!
        final_detail = result.post_detail
        if body.facebook_enabled and body.facebook_pages and not result.deduplicated:
            from uuid import uuid4

            now_utc = format_utc(active_clock.now())
            first_ov = body.facebook_pages[0]
            first_fb_target = next(
                (t for t in result.post_detail.targets if t.platform == Platform.FACEBOOK), None
            )
            if first_fb_target is not None:
                opts = dict(first_fb_target.options)
                if first_ov.title:
                    opts["title"] = first_ov.title
                if first_ov.description:
                    opts["description"] = first_ov.description
                if first_ov.hashtags is not None:
                    opts["hashtags"] = [
                        h.lstrip("#").strip() for h in first_ov.hashtags if h.strip()
                    ]
                if first_ov.caption_filename:
                    cname = Path(first_ov.caption_filename.strip()).name
                    if cname.lower().endswith(".txt"):
                        opts["caption_filename"] = cname
                if first_ov.caption_path:
                    cpath = first_ov.caption_path.strip()
                    if cpath.lower().endswith(".txt"):
                        opts["caption_path"] = cpath
                repo.update_target_options(db_path, first_fb_target.id, opts, now_utc=now_utc)
                eff_priv = first_fb_target.effective_privacy or "DRAFT"
                t_status = first_fb_target.status
                t_dry = first_fb_target.dry_run
            else:
                eff_priv = "DRAFT"
                t_status = JobStatus.QUEUED
                t_dry = body.dry_run or cfg.dry_run

            seen_fb = {first_ov.page_id}
            from autoposter.core.studio_utils import expand_spintax, vary_hashtags

            for p_idx, extra in enumerate(body.facebook_pages[1:], start=1):
                if extra.page_id in seen_fb:
                    continue
                seen_fb.add(extra.page_id)
                base_desc = extra.description if extra.description else body.description
                base_tags = (
                    [h.lstrip("#").strip() for h in extra.hashtags if h.strip()]
                    if extra.hashtags is not None
                    else [h.lstrip("#").strip() for h in body.hashtags if h.strip()]
                )
                e_opts: dict[str, Any] = {
                    "mode": body.facebook_mode,
                    "title": expand_spintax(extra.title or body.title, seed_index=p_idx),
                    "description": expand_spintax(base_desc, seed_index=p_idx),
                    "hashtags": vary_hashtags(base_tags, seed_index=p_idx),
                }
                if body.facebook_first_comment:
                    e_opts["first_comment"] = body.facebook_first_comment
                extra_cap = extra.caption_filename or body.caption_filename
                if extra_cap:
                    cname = Path(extra_cap.strip()).name
                    if cname.lower().endswith(".txt"):
                        e_opts["caption_filename"] = cname
                extra_cap_path = extra.caption_path or body.caption_path
                if extra_cap_path:
                    cpath = extra_cap_path.strip()
                    if cpath.lower().endswith(".txt"):
                        e_opts["caption_path"] = cpath
                repo.add_facebook_target_to_post(
                    db_path,
                    post_id=result.post_detail.post.id,
                    target_id=str(uuid4()),
                    page_external_id=extra.page_id,
                    options=e_opts,
                    effective_privacy=eff_priv,
                    dry_run=t_dry,
                    status=t_status,
                    now_utc=now_utc,
                    event_message=f"Queued shared video for Facebook Page {extra.page_id}.",
                )
            reloaded = repo.get_post_detail(db_path, result.post_detail.post.id)
            if reloaded is not None:
                final_detail = reloaded
        return JSONResponse(
            {
                "dry_run": False,
                "deduplicated": result.deduplicated,
                "duplicate_video_warning": result.duplicate_video_warning,
                "post": final_detail.model_dump(mode="json"),
            }
        )

    @app.post("/api/posts/batch-facebook")
    async def api_create_facebook_batch(body: FacebookBatchRequest) -> JSONResponse:
        """Create 1 post per selected Facebook Page with its own video/title/caption/hashtags."""
        created: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        now_utc = format_utc(active_clock.now())

        for idx, item in enumerate(body.items):
            if item.mode not in {"reel", "video"}:
                errors.append({"index": idx, "page_id": item.page_id, "error": "Invalid mode."})
                continue
            video_path = Path(item.video_path)
            thumb_name = Path(item.thumbnail_path).name if item.thumbnail_path else None
            clean_tags = [h.lstrip("#").strip() for h in item.hashtags if h.strip()]
            fb_target: dict[str, Any] = {
                "account": item.page_id,
                "mode": item.mode,
                "description": item.description,
            }
            if item.first_comment:
                fb_target["first_comment"] = item.first_comment
            sidecar_dict: dict[str, Any] = {
                "schema_version": 1,
                "title": item.title,
                "description": item.description,
                "hashtags": clean_tags,
                "privacy": item.privacy.value,
                "ai_generated": item.ai_generated,
                "scheduled_at": item.scheduled_at or None,
                "thumbnail": thumb_name,
                "targets": {"facebook": fb_target},
            }
            if item.idempotency_key:
                sidecar_dict["idempotency_key"] = item.idempotency_key

            temp_meta = paths.diagnostics_dir / ascii_temp_name("fb-batch", ".json")
            try:
                temp_meta.write_text(
                    json.dumps(sidecar_dict, ensure_ascii=False), encoding="utf-8"
                )
                result = await add_post_from_sidecar(
                    cfg,
                    video_path,
                    temp_meta,
                    source=PostSource.UI,
                    clock=active_clock,
                )
                assert result.post_detail is not None
                # Keep per-page title & hashtags in target options without changing Sidecar v1.
                for target in result.post_detail.targets:
                    opts = dict(target.options)
                    opts["title"] = item.title
                    opts["hashtags"] = clean_tags
                    if item.caption_filename:
                        cap_name = Path(item.caption_filename.strip()).name
                        if cap_name.lower().endswith(".txt"):
                            opts["caption_filename"] = cap_name
                    if item.caption_path:
                        cap_full = item.caption_path.strip()
                        if cap_full.lower().endswith(".txt"):
                            opts["caption_path"] = cap_full
                    repo.update_target_options(db_path, target.id, opts, now_utc=now_utc)
                created.append(
                    {
                        "page_id": item.page_id,
                        "post_id": result.post_detail.post.id,
                        "deduplicated": result.deduplicated,
                        "duplicate_video_warning": result.duplicate_video_warning,
                    }
                )
            except (ValidationFailureError, ProbeError, ValueError) as exc:
                errors.append({"index": idx, "page_id": item.page_id, "error": str(exc)})
            finally:
                temp_meta.unlink(missing_ok=True)

        await hub.publish("queue_updated", {"batch_facebook": len(created)})
        status_code = 200 if created else 400
        return JSONResponse({"created": created, "errors": errors}, status_code=status_code)

    @app.post("/api/posts/upload")
    async def api_upload_video_file(
        video: UploadFile = File(...),  # noqa: B008
        metadata: str = Form(...),
    ) -> JSONResponse:
        if free_disk_mb(paths.root) < cfg.min_free_disk_mb:
            raise HTTPException(status_code=507, detail="Insufficient free disk space.")
        uploads_dir = paths.root / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        # Never trust client filename for storage path; preserve extension safely.
        raw_ext = Path(video.filename or "video.mp4").suffix.lower()
        safe_ext = raw_ext if raw_ext in {".mp4", ".mov", ".mkv", ".webm"} else ".mp4"
        saved_video = uploads_dir / ascii_temp_name("upload", safe_ext)
        temp_meta = paths.diagnostics_dir / ascii_temp_name("upload-meta", ".json")
        try:
            with saved_video.open("wb") as out_fh:
                while True:
                    chunk = await video.read(MIB)
                    if not chunk:
                        break
                    out_fh.write(chunk)
            payload = json.loads(metadata)
            extra_fb_pages = payload.pop("facebook_pages", None) or []
            upload_caption_path = str(payload.pop("caption_path", None) or "").strip()
            upload_caption_name = str(payload.pop("caption_filename", None) or "").strip()
            if extra_fb_pages and isinstance(payload.get("targets"), dict):
                fb_t = payload["targets"].get("facebook")
                if isinstance(fb_t, dict) and extra_fb_pages[0].get("page_id"):
                    fb_t["account"] = str(extra_fb_pages[0]["page_id"])
            temp_meta.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            result = await add_post_from_sidecar(
                cfg, saved_video, temp_meta, source=PostSource.UI, clock=active_clock
            )
            if result.post_detail is not None:
                from uuid import uuid4

                from autoposter.core.studio_utils import expand_spintax, vary_hashtags

                final_upload_detail: Any = result.post_detail
                now_utc = format_utc(active_clock.now())
                first_fb_target = next(
                    (t for t in result.post_detail.targets if t.platform == Platform.FACEBOOK),
                    None,
                )
                for target in result.post_detail.targets:
                    opts = dict(target.options)
                    changed_opts = False
                    if upload_caption_path.lower().endswith(".txt"):
                        opts["caption_path"] = upload_caption_path
                        changed_opts = True
                    if upload_caption_name.lower().endswith(".txt"):
                        opts["caption_filename"] = Path(upload_caption_name).name
                        changed_opts = True
                    if target.platform == Platform.FACEBOOK:
                        opts.setdefault("title", result.post_detail.post.title)
                        opts.setdefault("hashtags", result.post_detail.post.hashtags)
                        changed_opts = True
                        if extra_fb_pages and isinstance(extra_fb_pages[0], dict):
                            ov0 = extra_fb_pages[0]
                            if ov0.get("title"):
                                opts["title"] = str(ov0["title"])
                            if ov0.get("description"):
                                opts["description"] = str(ov0["description"])
                            if isinstance(ov0.get("hashtags"), list):
                                opts["hashtags"] = [
                                    str(h).lstrip("#").strip()
                                    for h in ov0["hashtags"]
                                    if str(h).strip()
                                ]
                            if str(ov0.get("caption_path") or "").lower().endswith(".txt"):
                                opts["caption_path"] = str(ov0["caption_path"]).strip()
                            if str(ov0.get("caption_filename") or "").lower().endswith(".txt"):
                                opts["caption_filename"] = Path(
                                    str(ov0["caption_filename"]).strip()
                                ).name
                    if changed_opts:
                        repo.update_target_options(db_path, target.id, opts, now_utc=now_utc)
                if extra_fb_pages and len(extra_fb_pages) > 1 and not result.deduplicated:
                    seen_ids = {
                        str(extra_fb_pages[0].get("page_id"))
                        if isinstance(extra_fb_pages[0], dict)
                        else ""
                    }
                    fb_mode = str(
                        (payload.get("targets") or {}).get("facebook", {}).get("mode", "reel")
                    )
                    first_comment = (payload.get("targets") or {}).get("facebook", {}).get(
                        "first_comment"
                    )
                    for p_idx, ov in enumerate(extra_fb_pages[1:], start=1):
                        if not isinstance(ov, dict) or not ov.get("page_id"):
                            continue
                        pid_str = str(ov["page_id"])
                        if pid_str in seen_ids:
                            continue
                        seen_ids.add(pid_str)
                        b_desc = str(ov.get("description") or result.post_detail.post.description)
                        b_tags = (
                            [str(h).lstrip("#").strip() for h in ov["hashtags"] if str(h).strip()]
                            if isinstance(ov.get("hashtags"), list)
                            else list(result.post_detail.post.hashtags)
                        )
                        e_opts: dict[str, Any] = {
                            "mode": fb_mode,
                            "title": expand_spintax(
                                str(ov.get("title") or result.post_detail.post.title),
                                seed_index=p_idx,
                            ),
                            "description": expand_spintax(b_desc, seed_index=p_idx),
                            "hashtags": vary_hashtags(b_tags, seed_index=p_idx),
                        }
                        if first_comment:
                            e_opts["first_comment"] = str(first_comment)
                        ov_cp = str(ov.get("caption_path") or upload_caption_path or "").strip()
                        if ov_cp.lower().endswith(".txt"):
                            e_opts["caption_path"] = ov_cp
                        ov_cn = str(ov.get("caption_filename") or upload_caption_name or "").strip()
                        if ov_cn.lower().endswith(".txt"):
                            e_opts["caption_filename"] = Path(ov_cn).name
                        repo.add_facebook_target_to_post(
                            db_path,
                            post_id=result.post_detail.post.id,
                            target_id=str(uuid4()),
                            page_external_id=pid_str,
                            options=e_opts,
                            effective_privacy=(
                                first_fb_target.effective_privacy if first_fb_target else "DRAFT"
                            )
                            or "DRAFT",
                            dry_run=first_fb_target.dry_run if first_fb_target else cfg.dry_run,
                            status=(
                                first_fb_target.status if first_fb_target else JobStatus.QUEUED
                            ),
                            now_utc=now_utc,
                            event_message=f"Queued uploaded video for FB Page {pid_str}.",
                        )
                    reloaded = repo.get_post_detail(db_path, result.post_detail.post.id)
                    if reloaded is not None:
                        final_upload_detail = reloaded
            else:
                final_upload_detail = None
        except Exception as exc:
            saved_video.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            temp_meta.unlink(missing_ok=True)
            await video.close()
        await hub.publish("queue_updated", {"upload": True})
        assert final_upload_detail is not None
        return JSONResponse(
            {
                "deduplicated": result.deduplicated,
                "post": final_upload_detail.model_dump(mode="json"),
            }
        )

    @app.post("/api/targets/{target_id}/confirm")
    async def api_confirm_target(target_id: str, body: ConfirmRequest) -> dict[str, Any]:
        now_utc = format_utc(active_clock.now())
        try:
            updated = repo.confirm_paused_target(
                db_path,
                target_id,
                now_utc=now_utc,
                mark_published=body.mark_published,
            )
        except (LookupError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated.status == JobStatus.PUBLISHED:
            maybe_move_post_to_posted(db_path, updated.post_id, now_utc=now_utc)
        await hub.publish("queue_updated", {"target_id": target_id})
        return updated.model_dump(mode="json")

    @app.post("/api/targets/{target_id}/retry")
    async def api_retry_target(target_id: str) -> dict[str, Any]:
        try:
            updated = repo.manual_retry_target(
                db_path, target_id, now_utc=format_utc(active_clock.now())
            )
        except (LookupError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await hub.publish("queue_updated", {"target_id": target_id})
        return updated.model_dump(mode="json")

    @app.post("/api/targets/{target_id}/requeue")
    async def api_requeue_skipped_target(target_id: str) -> dict[str, Any]:
        """Clone a skipped/failed target into a fresh queued post bound to connected account."""
        from uuid import uuid4

        tgt = repo.get_target(db_path, target_id)
        if tgt is None:
            raise HTTPException(status_code=404, detail="Target not found.")
        try:
            detail = repo.clone_targets_for_requeue(
                db_path,
                source_post_id=tgt.post_id,
                target_ids=[target_id],
                new_post_id=str(uuid4()),
                new_idempotency_key=f"requeue-{uuid4()}",
                new_target_ids=[str(uuid4())],
                now_utc=format_utc(active_clock.now()),
            )
        except (LookupError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await hub.publish("queue_updated", {"requeued_post_id": detail.post.id})
        return {"post": detail.model_dump(mode="json")}

    @app.post("/api/posts/{post_id}/requeue")
    async def api_requeue_post(post_id: str) -> dict[str, Any]:
        """Re-queue ALL failed/skipped targets of a post as a fresh post (rebound if needed)."""
        from uuid import uuid4

        existing = repo.get_post_detail(db_path, post_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Post not found.")
        retryable = [
            t for t in existing.targets if t.status in {JobStatus.FAILED, JobStatus.SKIPPED}
        ]
        if not retryable:
            raise HTTPException(status_code=400, detail="No failed or skipped targets to retry.")
        try:
            detail = repo.clone_targets_for_requeue(
                db_path,
                source_post_id=post_id,
                target_ids=[t.id for t in retryable],
                new_post_id=str(uuid4()),
                new_idempotency_key=f"requeue-{uuid4()}",
                new_target_ids=[str(uuid4()) for _ in retryable],
                now_utc=format_utc(active_clock.now()),
            )
        except (LookupError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await hub.publish("queue_updated", {"requeued_post_id": detail.post.id})
        return {"post": detail.model_dump(mode="json")}

    @app.post("/api/queue/clear-skipped")
    async def api_clear_skipped() -> dict[str, int]:
        """Remove all skipped targets and old retried failed targets (DB only, keeps files)."""
        deleted_targets, deleted_posts = repo.clear_skipped_and_retried(db_path)
        await hub.publish("queue_updated", {"cleared_targets": deleted_targets})
        return {"deleted_targets": deleted_targets, "deleted_posts": deleted_posts}

    @app.post("/api/posts/{post_id}/clear")
    async def api_clear_post(post_id: str) -> dict[str, Any]:
        """Remove a post card whose targets are all skipped/failed (DB only, keeps files)."""
        try:
            deleted_targets = repo.clear_post_if_cleanupable(db_path, post_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await hub.publish("queue_updated", {"cleared_post_id": post_id})
        return {"deleted_targets": deleted_targets, "deleted_posts": 1}

    @app.post("/api/targets/{target_id}/clear")
    async def api_clear_target(target_id: str) -> dict[str, Any]:
        """Remove a single skipped/failed target row (DB only, keeps files)."""
        try:
            _, deleted_post = repo.clear_target_by_id(db_path, target_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await hub.publish("queue_updated", {"cleared_target_id": target_id})
        return {"deleted_targets": 1, "deleted_posts": 1 if deleted_post else 0}

    @app.post("/api/targets/{target_id}/cancel")
    async def api_cancel_target(target_id: str) -> dict[str, Any]:
        try:
            skipped, untouched = cancel_job(cfg, target_id, clock=active_clock)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await hub.publish("queue_updated", {"target_id": target_id})
        return {
            "skipped": [t.id for t in skipped],
            "untouched": [t.id for t in untouched],
        }

    @app.post("/api/targets/{target_id}/resolve")
    async def api_resolve_target(target_id: str, body: ResolveRequest) -> dict[str, Any]:
        now_utc = format_utc(active_clock.now())
        try:
            updated = repo.resolve_needs_review(
                db_path,
                target_id,
                action=body.action,
                live_url=body.live_url,
                now_utc=now_utc,
            )
        except (LookupError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated.status == JobStatus.PUBLISHED:
            maybe_move_post_to_posted(db_path, updated.post_id, now_utc=now_utc)
        await hub.publish("queue_updated", {"target_id": target_id})
        return updated.model_dump(mode="json")

    @app.get("/api/accounts")
    async def api_accounts() -> dict[str, Any]:
        accounts = repo.list_accounts(db_path)
        return {"accounts": [a.model_dump(mode="json") for a in accounts]}

    @app.post("/api/accounts/{account_id}/set-default")
    async def api_set_default_account(account_id: int) -> dict[str, Any]:
        try:
            updated = repo.set_default_account(db_path, account_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await hub.publish("accounts_updated", {"default_account_id": account_id})
        return {"account": updated.model_dump(mode="json")}

    @app.post("/api/accounts/oauth/{platform}/start")
    async def api_start_local_oauth(
        platform: str, body: OAuthStartOptions | None = None
    ) -> dict[str, str]:
        """Generate an OAuth login URL so users can connect/add accounts right from UI."""
        opts = body or OAuthStartOptions()
        if platform == "youtube":
            if not cfg.youtube_client_id or not cfg.youtube_client_secret:
                raise HTTPException(
                    status_code=400,
                    detail="Set YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET in .env first.",
                )
            redirect_uri = f"http://127.0.0.1:{cfg.web_port}/oauth/youtube/callback"
            state_tok, pending = oauth_states.issue("youtube", redirect_uri)
            auth_url = build_youtube_auth_url(
                client_id=cfg.youtube_client_id,
                redirect_uri=redirect_uri,
                state=state_tok,
                code_verifier=pending.code_verifier,
            )
            return {"authorize_url": auth_url, "redirect_uri": redirect_uri}

        if platform == "facebook":
            if not cfg.meta_app_id or not cfg.meta_app_secret or not cfg.meta_graph_version:
                raise HTTPException(
                    status_code=400,
                    detail="Set META_APP_ID, META_APP_SECRET, and META_GRAPH_VERSION in .env.",
                )
            redirect_uri = f"http://{cfg.meta_redirect_host}:{cfg.web_port}/oauth/facebook/callback"
            state_tok, _ = oauth_states.issue("facebook", redirect_uri)
            oauth_meta[state_tok] = {
                "with_business": opts.with_business,
                "with_comments": opts.with_comments,
            }
            auth_url = build_facebook_auth_url(
                app_id=cfg.meta_app_id,
                graph_version=cfg.meta_graph_version,
                redirect_uri=redirect_uri,
                state=state_tok,
                include_comments=opts.with_comments,
                include_business=opts.with_business,
                rerequest=opts.rerequest,
            )
            return {"authorize_url": auth_url, "redirect_uri": redirect_uri}

        if platform == "tiktok":
            if not cfg.tiktok_client_key or not cfg.tiktok_client_secret:
                raise HTTPException(
                    status_code=400,
                    detail="Set TIKTOK_CLIENT_KEY and TIKTOK_CLIENT_SECRET in .env first.",
                )
            redirect_uri = f"http://127.0.0.1:{cfg.web_port}/oauth/tiktok/callback"
            state_tok, pending = oauth_states.issue("tiktok", redirect_uri)
            auth_url = build_tiktok_auth_url(
                client_key=cfg.tiktok_client_key,
                redirect_uri=redirect_uri,
                state=state_tok,
                code_verifier=pending.code_verifier,
                include_direct_post=cfg.tiktok_direct_post_enabled,
            )
            return {"authorize_url": auth_url, "redirect_uri": redirect_uri}

        raise HTTPException(status_code=404, detail="Unsupported platform.")

    @app.get("/oauth/{platform}/callback")
    async def api_local_oauth_callback(
        platform: str,
        code: str | None = Query(default=None),
        state: str | None = Query(default=None),
        error: str | None = Query(default=None),
    ) -> HTMLResponse:
        """Handle loopback OAuth callback inside the live dashboard server."""
        if error:
            return HTMLResponse(
                f"<h1>Authorization cancelled</h1><p>{html.escape(error)}</p>", status_code=400
            )
        if not code or not state:
            return HTMLResponse("<h1>Missing code or state.</h1>", status_code=400)
        try:
            used = oauth_states.consume(state, platform)
        except OAuthStateError as exc:
            return HTMLResponse(
                f"<h1>Invalid OAuth state</h1><p>{html.escape(str(exc))}</p>", status_code=400
            )
        meta_opts = oauth_meta.pop(state, {})
        now_utc = format_utc(active_clock.now())
        try:
            if platform == "youtube":
                yt = uploaders[Platform.YOUTUBE]
                assert isinstance(yt, YouTubeUploader)
                info = await yt.exchange_code(
                    code=code, redirect_uri=used.redirect_uri, code_verifier=used.code_verifier
                )
                acc = repo.upsert_account(
                    db_path,
                    platform=Platform.YOUTUBE,
                    external_id=info["channel_id"],
                    display_name=info["display_name"],
                    now_utc=now_utc,
                )
                store.save_token(
                    account_id=acc.id,
                    kind="user",
                    access_token=info["access_token"],
                    refresh_token=info["refresh_token"],
                    scopes=info["scopes"],
                    access_expires_at=info["access_expires_at"],
                    refresh_expires_at=None,
                    now_utc=now_utc,
                )
                summary = f"Connected YouTube channel: {html.escape(acc.display_name)}"
            elif platform == "facebook":
                fb = uploaders[Platform.FACEBOOK]
                assert isinstance(fb, FacebookUploader)
                ll = await fb.exchange_code_for_long_lived_user_token(
                    code=code, redirect_uri=used.redirect_uri
                )
                with_biz = bool(meta_opts.get("with_business", True))
                pages = await fb.list_pages(ll["access_token"], include_business=with_biz)
                for page in pages:
                    acc = repo.upsert_account(
                        db_path,
                        platform=Platform.FACEBOOK,
                        external_id=page["page_id"],
                        display_name=page["name"],
                        now_utc=now_utc,
                    )
                    store.save_token(
                        account_id=acc.id,
                        kind="user",
                        access_token=ll["access_token"],
                        refresh_token=None,
                        scopes="pages_show_list pages_read_engagement pages_manage_posts",
                        access_expires_at=ll["access_expires_at"],
                        refresh_expires_at=None,
                        now_utc=now_utc,
                    )
                    store.save_token(
                        account_id=acc.id,
                        kind="page",
                        access_token=page["access_token"],
                        refresh_token=None,
                        scopes="pages_show_list pages_read_engagement pages_manage_posts",
                        access_expires_at=None,
                        refresh_expires_at=None,
                        now_utc=now_utc,
                    )
                summary = f"Connected {len(pages)} Facebook Page(s)!"
            elif platform == "tiktok":
                tt = uploaders[Platform.TIKTOK]
                assert isinstance(tt, TikTokUploader)
                info = await tt.exchange_code(
                    code=code, redirect_uri=used.redirect_uri, code_verifier=used.code_verifier
                )
                acc = repo.upsert_account(
                    db_path,
                    platform=Platform.TIKTOK,
                    external_id=info["open_id"],
                    display_name=info["display_name"],
                    now_utc=now_utc,
                )
                store.save_token(
                    account_id=acc.id,
                    kind="user",
                    access_token=info["access_token"],
                    refresh_token=info["refresh_token"],
                    scopes=info["scopes"],
                    access_expires_at=info["access_expires_at"],
                    refresh_expires_at=info["refresh_expires_at"],
                    now_utc=now_utc,
                )
                summary = f"Connected TikTok account: {html.escape(acc.display_name)}"
            else:
                return HTMLResponse("<h1>Unsupported platform.</h1>", status_code=400)
        except Exception as exc:
            return HTMLResponse(
                f"<h1>Connection failed</h1><p>{html.escape(str(exc))}</p>", status_code=502
            )

        await hub.publish("accounts_updated", {"platform": platform})
        return HTMLResponse(
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<title>Connected</title></head><body>"
            f"<h1>{summary}</h1>"
            "<p>You can close this tab and return to DAVIN Autoposter Studio.</p>"
            "</body></html>"
        )

    def _compute_local_analytics() -> dict[str, Any]:
        from datetime import UTC, datetime, timedelta

        accounts = repo.list_accounts(db_path)
        posts = list_posts(cfg, limit=500)
        cache_file = paths.root / "analytics_cache.json"
        live_cache: dict[str, Any] = {}
        if cache_file.is_file():
            with contextlib.suppress(ValueError, OSError):
                live_cache = json.loads(cache_file.read_text(encoding="utf-8"))

        status_counts: dict[str, int] = {
            "total_targets": 0,
            "published": 0,
            "queued": 0,
            "scheduled": 0,
            "working": 0,
            "action_needed": 0,
            "failed": 0,
            "skipped": 0,
        }
        per_platform: dict[str, dict[str, int]] = {
            "youtube": {"total": 0, "published": 0, "queued": 0, "failed": 0},
            "facebook": {"total": 0, "published": 0, "queued": 0, "failed": 0},
            "tiktok": {"total": 0, "published": 0, "queued": 0, "failed": 0},
        }
        per_account: dict[int, dict[str, Any]] = {}
        for acc in accounts:
            if acc.external_id == "default" and acc.status.value == "reauth_required":
                continue
            per_account[acc.id] = {
                "account_id": acc.id,
                "platform": acc.platform.value,
                "external_id": acc.external_id,
                "display_name": acc.display_name,
                "status": acc.status.value,
                "total": 0,
                "published": 0,
                "queued": 0,
                "working": 0,
                "failed": 0,
                "skipped": 0,
                "bytes_uploaded": 0,
                "last_published_at": None,
                "live": live_cache.get(str(acc.id)),
            }

        today = datetime.now(UTC).date()
        trend_keys = [(today - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
        trend_map: dict[str, dict[str, Any]] = {
            k: {"date": k, "published": 0, "total": 0} for k in trend_keys
        }
        total_bytes = 0
        recent_events: list[dict[str, Any]] = []

        for detail in posts:
            p = detail.post
            created_day = p.created_at[:10]
            for tgt in detail.targets:
                status_counts["total_targets"] += 1
                st = tgt.status.value
                plat = tgt.platform.value
                plat_bucket = per_platform.setdefault(
                    plat, {"total": 0, "published": 0, "queued": 0, "failed": 0}
                )
                plat_bucket["total"] += 1
                if created_day in trend_map:
                    trend_map[created_day]["total"] += 1

                if st == "published":
                    status_counts["published"] += 1
                    plat_bucket["published"] += 1
                    total_bytes += p.video_size
                    pub_day = (tgt.published_at or tgt.updated_at)[:10]
                    if pub_day in trend_map:
                        trend_map[pub_day]["published"] += 1
                elif st in {"queued", "draft"}:
                    if p.scheduled_at:
                        status_counts["scheduled"] += 1
                    else:
                        status_counts["queued"] += 1
                    plat_bucket["queued"] += 1
                elif st in {"validating", "uploading", "processing"}:
                    status_counts["working"] += 1
                    plat_bucket["queued"] += 1
                elif st in {"paused_user_action", "needs_review"}:
                    status_counts["action_needed"] += 1
                elif st == "failed":
                    status_counts["failed"] += 1
                    plat_bucket["failed"] += 1
                elif st == "skipped":
                    status_counts["skipped"] += 1

                ab = per_account.get(tgt.account_id)
                if ab is not None:
                    ab["total"] += 1
                    if st == "published":
                        ab["published"] += 1
                        ab["bytes_uploaded"] += p.video_size
                        ts = tgt.published_at or tgt.updated_at
                        if not ab["last_published_at"] or ts > ab["last_published_at"]:
                            ab["last_published_at"] = ts
                    elif st in {"queued", "draft"}:
                        ab["queued"] += 1
                    elif st in {"validating", "uploading", "processing"}:
                        ab["working"] += 1
                    elif st == "failed":
                        ab["failed"] += 1
                    elif st == "skipped":
                        ab["skipped"] += 1

                for ev in detail.events_by_target.get(tgt.id, [])[-2:]:
                    recent_events.append(
                        {
                            "at": ev.at,
                            "platform": plat,
                            "title": p.title,
                            "to_status": ev.to_status,
                            "message": ev.message,
                        }
                    )

        account_list = []
        for ab in per_account.values():
            denom = ab["published"] + ab["failed"]
            ab["success_rate"] = round((ab["published"] / denom) * 100) if denom > 0 else 100
            account_list.append(ab)
        account_list.sort(key=lambda x: (x["platform"], -x["published"], x["display_name"].lower()))

        denom_all = status_counts["published"] + status_counts["failed"]
        success_rate = (
            round((status_counts["published"] / denom_all) * 100) if denom_all > 0 else 100
        )
        recent_events.sort(key=lambda x: str(x["at"]), reverse=True)

        return {
            "summary": {
                "total_posts": len(posts),
                "connected_accounts": len(account_list),
                "success_rate": success_rate,
                "total_mb": round(total_bytes / (1024 * 1024), 1),
                **status_counts,
            },
            "platforms": per_platform,
            "trend_7d": list(trend_map.values()),
            "accounts": account_list,
            "recent_events": recent_events[:12],
            "synced_at": live_cache.get("_synced_at"),
        }

    @app.get("/api/analytics")
    async def api_analytics() -> dict[str, Any]:
        return _compute_local_analytics()

    @app.post("/api/analytics/sync-live")
    async def api_analytics_sync_live() -> dict[str, Any]:
        """Fetch read-only live stats from official YouTube & Facebook APIs and cache locally."""
        accounts = repo.list_accounts(db_path)
        cache_file = paths.root / "analytics_cache.json"
        live_cache: dict[str, Any] = {}
        if cache_file.is_file():
            with contextlib.suppress(ValueError, OSError):
                live_cache = json.loads(cache_file.read_text(encoding="utf-8"))

        ver = cfg.meta_graph_version or "v27.0"
        synced = 0
        errors: list[str] = []

        async with httpx.AsyncClient(timeout=10.0) as client:
            for acc in accounts:
                if acc.external_id == "default" or acc.status.value != "connected":
                    continue
                if acc.platform == Platform.YOUTUBE:
                    from autoposter.uploaders.youtube import YouTubeUploader

                    yt_up = uploaders.get(Platform.YOUTUBE)
                    tok = store.get_token(acc.id, kind="user")
                    if not tok or not tok.access_token:
                        continue
                    access_tok = tok.access_token
                    if isinstance(yt_up, YouTubeUploader) and tok.refresh_token:
                        with contextlib.suppress(Exception):
                            access_tok = await yt_up.get_valid_access_token(acc.id)
                    try:
                        resp = await client.get(
                            "https://www.googleapis.com/youtube/v3/channels",
                            params={"part": "statistics", "id": acc.external_id},
                            headers={"Authorization": f"Bearer {access_tok}"},
                        )
                        if (
                            resp.status_code == 401
                            and isinstance(yt_up, YouTubeUploader)
                            and tok.refresh_token
                        ):
                            with contextlib.suppress(Exception):
                                access_tok = await yt_up.get_valid_access_token(
                                    acc.id, force_refresh=True
                                )
                                resp = await client.get(
                                    "https://www.googleapis.com/youtube/v3/channels",
                                    params={"part": "statistics", "id": acc.external_id},
                                    headers={"Authorization": f"Bearer {access_tok}"},
                                )
                        if resp.status_code == 200:
                            items = resp.json().get("items") or []
                            if items:
                                stats = items[0].get("statistics") or {}
                                live_cache[str(acc.id)] = {
                                    "subscribers": int(stats.get("subscriberCount") or 0),
                                    "views": int(stats.get("viewCount") or 0),
                                    "videos": int(stats.get("videoCount") or 0),
                                }
                                synced += 1
                        else:
                            errors.append(f"YouTube {acc.display_name}: HTTP {resp.status_code}")
                    except httpx.HTTPError:
                        errors.append(f"YouTube {acc.display_name}: network error")

                elif acc.platform == Platform.FACEBOOK and acc.external_id.isdigit():
                    tok = store.get_token(acc.id, kind="page")
                    if not tok or not tok.access_token:
                        continue
                    try:
                        resp = await client.get(
                            f"https://graph.facebook.com/{ver}/{acc.external_id}",
                            params={"fields": "fan_count,followers_count,name"},
                            headers={"Authorization": f"Bearer {tok.access_token}"},
                        )
                        if resp.status_code == 200:
                            data = resp.json()
                            live_cache[str(acc.id)] = {
                                "followers": int(data.get("followers_count") or 0),
                                "likes": int(data.get("fan_count") or 0),
                            }
                            synced += 1
                        else:
                            errors.append(f"FB {acc.display_name}: HTTP {resp.status_code}")
                    except httpx.HTTPError:
                        errors.append(f"FB {acc.display_name}: network error")

                elif acc.platform == Platform.TIKTOK:
                    live_cache[str(acc.id)] = {
                        "note": "TikTok live stats require user.info.stats scope."
                    }

        live_cache["_synced_at"] = format_utc(active_clock.now())
        cache_file.write_text(
            json.dumps(live_cache, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        result = _compute_local_analytics()
        result["sync_result"] = {"synced": synced, "errors": errors}
        return result

    @app.get("/api/accounts/{account_id}/avatar")
    async def api_account_avatar(account_id: int) -> Response:
        """Serve locally cached Facebook Page profile picture (never leaks Page tokens)."""
        account = next((a for a in repo.list_accounts(db_path) if a.id == account_id), None)
        if account is None or account.platform != Platform.FACEBOOK:
            raise HTTPException(status_code=404, detail="Avatar not available.")
        if account.external_id == "default" or not account.external_id.isdigit():
            raise HTTPException(status_code=404, detail="Avatar not available.")

        avatars_dir = paths.root / "avatars"
        avatars_dir.mkdir(parents=True, exist_ok=True)
        cache_file = avatars_dir / f"fb_{account.id}.bin"
        meta_file = avatars_dir / f"fb_{account.id}.ctype"
        max_age_sec = 86400

        if (
            cache_file.is_file()
            and meta_file.is_file()
            and (time.time() - cache_file.stat().st_mtime) < max_age_sec
        ):
            ctype = meta_file.read_text(encoding="ascii", errors="ignore").strip() or "image/jpeg"
            return FileResponse(
                cache_file,
                media_type=ctype,
                headers={"Cache-Control": "public, max-age=3600"},
            )

        tok = store.get_token(account.id, kind="page")
        if tok is None or not tok.access_token:
            raise HTTPException(status_code=404, detail="No Page token.")
        ver = cfg.meta_graph_version or "v27.0"
        pic_url = (
            f"https://graph.facebook.com/{ver}/{account.external_id}/picture"
            "?type=square&width=128&height=128"
        )
        try:
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                resp = await client.get(
                    pic_url, headers={"Authorization": f"Bearer {tok.access_token}"}
                )
        except httpx.HTTPError as exc:
            log.debug("Avatar fetch failed for account %s: %s", account.id, exc)
            raise HTTPException(status_code=404, detail="Avatar fetch failed.") from exc

        ctype = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if (
            resp.status_code != 200
            or not ctype.startswith("image/")
            or not resp.content
            or len(resp.content) > 512 * 1024
        ):
            raise HTTPException(status_code=404, detail="Avatar unavailable.")

        cache_file.write_bytes(resp.content)
        meta_file.write_text(ctype, encoding="ascii")
        return Response(
            content=resp.content,
            media_type=ctype,
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.post("/api/accounts/facebook/import-token")
    async def api_import_fb_token(body: ImportFbTokenRequest) -> dict[str, Any]:
        fb = uploaders[Platform.FACEBOOK]
        assert isinstance(fb, FacebookUploader)
        try:
            info = await fb.inspect_imported_token(body.user_token)
            long_lived = await fb.exchange_long_lived_user_token(body.user_token)
            pages = await fb.list_pages(long_lived["access_token"])
            now_utc = format_utc(active_clock.now())
            saved: list[dict[str, Any]] = []
            for page in pages:
                acc = repo.upsert_account(
                    db_path,
                    platform=Platform.FACEBOOK,
                    external_id=page["page_id"],
                    display_name=page["name"],
                    now_utc=now_utc,
                )
                store.save_token(
                    account_id=acc.id,
                    kind="user",
                    access_token=long_lived["access_token"],
                    refresh_token=None,
                    scopes=" ".join(info["scopes"]),
                    access_expires_at=long_lived["access_expires_at"],
                    refresh_expires_at=None,
                    now_utc=now_utc,
                )
                store.save_token(
                    account_id=acc.id,
                    kind="page",
                    access_token=page["access_token"],
                    refresh_token=None,
                    scopes=" ".join(info["scopes"]),
                    access_expires_at=None,
                    refresh_expires_at=None,
                    now_utc=now_utc,
                )
                saved.append(acc.model_dump(mode="json"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await hub.publish("accounts_updated", {"count": len(saved)})
        return {"pages": saved}

    @app.get("/api/logs")
    async def api_logs(limit: int = Query(default=200, ge=1, le=1000)) -> dict[str, Any]:
        return {"entries": _read_redacted_logs(paths.logs_dir, limit=limit)}

    @app.patch("/api/settings")
    async def api_update_settings(body: SettingsUpdateRequest) -> dict[str, Any]:
        now_utc = format_utc(active_clock.now())
        if body.ui_lang is not None:
            repo.set_setting(db_path, "ui_lang", body.ui_lang.value, now_utc)
        if body.missed_policy is not None:
            repo.set_setting(db_path, "missed_policy", body.missed_policy.value, now_utc)
        if body.move_posted_to_folder is not None:
            repo.set_setting(db_path, "move_posted_to_folder", body.move_posted_to_folder, now_utc)
        if body.production_mode is not None:
            if body.production_mode:
                if cfg.safe_mode_lock:
                    raise HTTPException(
                        status_code=400,
                        detail="SAFE_MODE_LOCK=true in .env blocks enabling production mode.",
                    )
                if body.confirm_text != "ENABLE PRODUCTION":
                    raise HTTPException(
                        status_code=400,
                        detail="Type 'ENABLE PRODUCTION' exactly to enable production mode.",
                    )
            repo.set_setting(db_path, "production_mode", body.production_mode, now_utc)
        await hub.publish("settings_updated", {})
        prod_mode = bool(repo.get_setting(db_path, "production_mode", False))
        return {
            "safe_mode": is_safe_mode(cfg, production_mode_setting=prod_mode),
            "production_mode": prod_mode,
        }

    @app.post("/api/backup")
    async def api_backup() -> dict[str, str]:
        dest = create_backup(cfg, clock=active_clock)
        _prune_old_backups(paths.backups_dir, keep=MAX_KEEP_BACKUPS)
        return {"backup_path": str(dest)}

    return app
