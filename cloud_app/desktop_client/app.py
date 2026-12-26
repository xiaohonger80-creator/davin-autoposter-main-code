"""Local FastAPI UI for the Hybrid Desktop Client (ZERO client secrets inside).

Includes a restart-safe background Post Scheduler that auto-posts due jobs across
YouTube, Facebook Pages, and TikTok Direct Post when their scheduled time arrives.
"""

from __future__ import annotations

import asyncio
import logging
import os
import webbrowser
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from cloud_app.desktop_client.broker_client import BrokerClient, BrokerError
from cloud_app.desktop_client.direct_upload import (
    TikTokDirectPostOptions,
    compose_caption,
    upload_facebook_reel_direct,
    upload_tiktok_direct_post,
    upload_youtube_direct,
    validate_tiktok_direct_post_options,
)
from cloud_app.desktop_client.integrity import verify_manifest
from cloud_app.desktop_client.local_queue import (
    LocalJobQueue,
    normalize_utc_iso,
    now_utc_iso,
)

log = logging.getLogger(__name__)
APP_ROOT = Path(__file__).resolve().parent
STATIC_DIR = APP_ROOT / "static"
ALLOWED_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}


def _safe_video_path(raw: str) -> Path:
    if "\x00" in raw or not raw.strip():
        raise HTTPException(status_code=400, detail="Invalid video path.")
    p = Path(raw.strip())
    if p.suffix.lower() not in ALLOWED_VIDEO_EXTS:
        raise HTTPException(status_code=400, detail="Unsupported video file format.")
    if not p.is_file():
        raise HTTPException(status_code=400, detail="Selected video file was not found.")
    return p


class DesktopLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    server_url: str = "http://127.0.0.1:8780"
    email: str
    password: str
    display_name: str = ""
    mode: str = "login"  # login | register


class FacebookBatchItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_id: str
    page_name: str = ""
    video_path: str
    title: str = Field(min_length=1)
    description: str = ""
    hashtags: list[str] = Field(default_factory=list)
    publish_state: str = "DRAFT"  # DRAFT | PUBLISHED
    scheduled_at: str | None = None


class FacebookBatchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[FacebookBatchItem] = Field(min_length=1)


class YouTubePostPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel_id: str
    channel_name: str = ""
    video_path: str
    title: str = Field(min_length=1)
    description: str = ""
    privacy_status: str = "private"
    made_for_kids: bool = False
    ai_generated: bool = False
    scheduled_at: str | None = None


class TikTokPostPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    open_id: str
    account_name: str = ""
    video_path: str
    options: TikTokDirectPostOptions
    scheduled_at: str | None = None


class ScheduleYouTubeTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel_id: str
    channel_name: str = ""
    privacy_status: str = "private"
    made_for_kids: bool = False
    ai_generated: bool = False
    title: str | None = None
    description: str | None = None


class ScheduleFacebookPageTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    page_id: str
    page_name: str = ""
    publish_state: str = "DRAFT"
    video_path: str | None = None
    title: str | None = None
    description: str | None = None
    hashtags: list[str] | None = None


class ScheduleTikTokTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    open_id: str
    account_name: str = ""
    options: TikTokDirectPostOptions


class ScheduleCreatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    video_path: str
    title: str = Field(min_length=1)
    description: str = ""
    hashtags: list[str] = Field(default_factory=list)
    scheduled_at: str | None = None
    post_now: bool = False
    youtube: ScheduleYouTubeTarget | None = None
    facebook_pages: list[ScheduleFacebookPageTarget] = Field(default_factory=list)
    tiktok: ScheduleTikTokTarget | None = None


class ReschedulePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scheduled_at: str | None = None  # None = Post Now


class ClickTelemetryPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_name: str = Field(min_length=1, max_length=64)
    meta: dict[str, Any] = Field(default_factory=dict)


def _validate_schedule_time(raw: str | None, *, allow_past: bool = False) -> str | None:
    if raw is None or not raw.strip():
        return None
    try:
        norm = normalize_utc_iso(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid scheduled_at: {exc}") from exc
    if norm and not allow_past and norm < now_utc_iso():
        raise HTTPException(
            status_code=400,
            detail="Scheduled time is in the past. Choose a future time or click Post Now.",
        )
    return norm


async def _execute_job(
    job: dict[str, Any],
    *,
    queue: LocalJobQueue,
    broker: BrokerClient,
    http_up: httpx.AsyncClient,
) -> dict[str, Any]:
    """Execute one claimed desktop upload job (already transitioned to 'uploading')."""
    job_id = str(job["id"])
    platform = str(job["platform"])
    account_id = str(job["account_id"])
    vpath = Path(str(job["video_path"]))
    opts: dict[str, Any] = dict(job.get("options") or {})

    if not vpath.is_file():
        err = f"Video file not found: {vpath}"
        queue.transition(job_id, "failed", err, last_error=err)
        return {"job_id": job_id, "platform": platform, "ok": False, "error": err}

    try:
        if platform == "facebook":
            state = str(opts.get("publish_state") or "DRAFT")
            tok = await broker.fetch_upload_token("facebook", account_id)
            out = await upload_facebook_reel_direct(
                http_up,
                page_id=account_id,
                page_access_token=str(tok["access_token"]),
                video_path=vpath,
                caption=str(job["caption"]),
                publish_state=state,
            )
            queue.transition(
                job_id,
                "published",
                f"Auto-posted Facebook Reel ({state}).",
                platform_post_id=str(out["video_id"]),
                platform_url=str(out["url"]),
            )
            return {"job_id": job_id, "platform": platform, "ok": True, **out}

        if platform == "youtube":
            privacy = str(opts.get("privacy_status") or "private")
            tok = await broker.fetch_upload_token("youtube", account_id)
            out = await upload_youtube_direct(
                http_up,
                access_token=str(tok["access_token"]),
                video_path=vpath,
                title=str(job["title"]),
                description=str(job["caption"]),
                privacy_status=privacy,
                made_for_kids=bool(opts.get("made_for_kids", False)),
                ai_generated=bool(opts.get("ai_generated", False)),
            )
            queue.transition(
                job_id,
                "published",
                f"Auto-posted to YouTube ({privacy}).",
                platform_post_id=str(out["video_id"]),
                platform_url=str(out["url"]),
            )
            return {"job_id": job_id, "platform": platform, "ok": True, **out}

        if platform == "tiktok":
            ci_resp = await broker.fetch_tiktok_creator_info(account_id)
            creator_info = ci_resp.get("creator_info") or {}
            tt_opts = TikTokDirectPostOptions.model_validate(opts)
            errors = validate_tiktok_direct_post_options(tt_opts, creator_info)
            if errors:
                err_msg = "; ".join(errors)
                queue.transition(job_id, "failed", err_msg, last_error=err_msg)
                return {"job_id": job_id, "platform": platform, "ok": False, "error": err_msg}
            tok = await broker.fetch_upload_token("tiktok", account_id)
            out = await upload_tiktok_direct_post(
                http_up,
                access_token=str(tok["access_token"]),
                video_path=vpath,
                opts=tt_opts,
                creator_info=creator_info,
            )
            queue.transition(
                job_id,
                "published",
                "Submitted scheduled TikTok Direct Post.",
                platform_post_id=str(out["publish_id"]),
            )
            return {"job_id": job_id, "platform": platform, "ok": True, **out}

        raise ValueError(f"Unsupported platform: {platform}")
    except Exception as exc:
        err = str(exc)
        queue.transition(job_id, "failed", err, last_error=err)
        return {"job_id": job_id, "platform": platform, "ok": False, "error": err}


def create_desktop_app(
    *,
    db_path: Path | None = None,
    server_url: str | None = None,
    broker_client: BrokerClient | None = None,
    upload_client: httpx.AsyncClient | None = None,
    start_scheduler: bool = True,
    scheduler_poll_seconds: float = 10.0,
) -> FastAPI:
    active_db = db_path or Path("data_desktop/local_queue.db")
    queue = LocalJobQueue(active_db)
    queue.recover_interrupted()
    integrity_report = verify_manifest(APP_ROOT)
    lock_server_url = os.getenv("DAVIN_LOCK_SERVER_URL", "false").lower() in {
        "1",
        "true",
        "yes",
    }
    default_server = (
        server_url or os.getenv("DAVIN_AUTH_SERVER_URL") or "http://127.0.0.1:8780"
    )
    broker = broker_client or BrokerClient(default_server)
    owns_upload_client = upload_client is None
    http_up = upload_client or httpx.AsyncClient(timeout=httpx.Timeout(120.0))
    stop_event = asyncio.Event()
    scheduler_lock = asyncio.Lock()
    tamper_reported = False

    async def report_tamper_if_needed() -> None:
        nonlocal tamper_reported
        if tamper_reported or integrity_report.get("ok", True) or not broker.bearer_token:
            return
        await broker.send_telemetry(
            category="file_integrity",
            event_name="desktop.file_tamper_detected",
            meta={
                "modified": ",".join(integrity_report.get("modified", []))[:180],
                "added": ",".join(integrity_report.get("added", []))[:180],
                "deleted": ",".join(integrity_report.get("deleted", []))[:180],
            },
        )
        tamper_reported = True

    async def run_scheduler_once(now_utc: str | None = None) -> list[dict[str, Any]]:
        if not broker.bearer_token:
            return []
        async with scheduler_lock:
            due = queue.claim_due_jobs(now_utc=now_utc, limit=20)
            results: list[dict[str, Any]] = []
            for job in due:
                res = await _execute_job(job, queue=queue, broker=broker, http_up=http_up)
                results.append(res)
            return results

    async def scheduler_loop() -> None:
        while not stop_event.is_set():
            try:
                await run_scheduler_once()
            except Exception as exc:
                log.warning("Scheduler tick error: %s", exc)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=scheduler_poll_seconds)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> Any:
        task: asyncio.Task[None] | None = None
        if start_scheduler:
            task = asyncio.create_task(scheduler_loop())
        try:
            yield
        finally:
            stop_event.set()
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if owns_upload_client:
                await http_up.aclose()
            await broker.aclose()

    app = FastAPI(
        title="DAVIN Autoposter Desktop",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.broker = broker
    app.state.queue = queue
    app.state.integrity_report = integrity_report
    app.state.run_scheduler_once = run_scheduler_once

    @app.middleware("http")
    async def desktop_security_headers(request: Any, call_next: Any) -> Any:
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
        return resp

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "index.html",
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )

    @app.get("/api/session")
    async def get_session() -> dict[str, Any]:
        # Hide raw developer server URL when locked for distributed end users.
        base_meta: dict[str, Any] = {
            "server_locked": lock_server_url,
            "integrity_ok": bool(integrity_report.get("ok", True)),
        }
        if not lock_server_url:
            base_meta["server_url"] = broker.server_url
        if not broker.bearer_token:
            return {"authenticated": False, **base_meta}
        try:
            me = await broker.me()
            await report_tamper_if_needed()
            return {"authenticated": True, **base_meta, **me}
        except BrokerError:
            return {"authenticated": False, **base_meta}

    @app.post("/api/session/login")
    async def session_login(body: DesktopLoginRequest) -> dict[str, Any]:
        if not lock_server_url:
            broker.server_url = body.server_url.rstrip("/")
        try:
            if body.mode == "register":
                name = body.display_name.strip() or body.email.split("@")[0]
                res = await broker.register(body.email, body.password, name)
            else:
                res = await broker.login(body.email, body.password)
            await report_tamper_if_needed()
            return res
        except BrokerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/telemetry/click")
    async def telemetry_click(body: ClickTelemetryPayload) -> dict[str, bool]:
        await broker.send_telemetry(
            category="ui_click", event_name=body.event_name, meta=body.meta
        )
        return {"ok": True}

    @app.post("/api/session/logout")
    async def session_logout() -> dict[str, bool]:
        try:
            await broker.logout()
        except BrokerError:
            broker.bearer_token = None
        return {"ok": True}

    @app.post("/api/oauth/{platform}/start")
    async def start_oauth(platform: str) -> dict[str, Any]:
        try:
            res = await broker.start_oauth(platform)
            url = str(res.get("authorize_url") or "")
            if url.startswith(("https://", "http://")):
                webbrowser.open(url)
            return res
        except BrokerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/fb-pages/refresh")
    async def refresh_fb_pages() -> dict[str, Any]:
        try:
            return await broker.refresh_facebook_pages()
        except BrokerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/tiktok/{open_id}/creator-info")
    async def tiktok_creator_info(open_id: str) -> dict[str, Any]:
        try:
            return await broker.fetch_tiktok_creator_info(open_id)
        except BrokerError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/jobs")
    async def list_jobs(status: str | None = Query(default=None)) -> dict[str, Any]:
        return {"jobs": queue.list_jobs(status=status), "server_now_utc": now_utc_iso()}

    @app.get("/api/analytics")
    async def desktop_analytics() -> dict[str, Any]:
        from datetime import UTC, datetime, timedelta

        jobs = queue.list_jobs(limit=500)
        connected_accounts: list[dict[str, Any]] = []
        fb_pages: list[dict[str, Any]] = []
        if broker.bearer_token:
            with suppress(BrokerError):
                me = await broker.me()
                connected_accounts = list(me.get("accounts") or [])
                fb_pages = list(me.get("facebook_pages") or [])

        per_platform: dict[str, dict[str, int]] = {
            "youtube": {"total": 0, "published": 0, "scheduled": 0, "failed": 0},
            "facebook": {"total": 0, "published": 0, "scheduled": 0, "failed": 0},
            "tiktok": {"total": 0, "published": 0, "scheduled": 0, "failed": 0},
        }
        per_account: dict[str, dict[str, Any]] = {}
        for acc in connected_accounts:
            if acc.get("platform") == "facebook":
                continue
            key = f"{acc.get('platform')}:{acc.get('external_id')}"
            per_account[key] = {
                "platform": str(acc.get("platform")),
                "account_id": str(acc.get("external_id")),
                "display_name": str(acc.get("display_name") or acc.get("external_id")),
                "total": 0,
                "published": 0,
                "scheduled": 0,
                "failed": 0,
                "last_published_at": None,
            }
        for pg in fb_pages:
            key = f"facebook:{pg.get('page_id')}"
            per_account[key] = {
                "platform": "facebook",
                "account_id": str(pg.get("page_id")),
                "display_name": str(pg.get("name") or pg.get("page_id")),
                "total": 0,
                "published": 0,
                "scheduled": 0,
                "failed": 0,
                "last_published_at": None,
            }

        counts = {
            "total": len(jobs),
            "published": 0,
            "scheduled": 0,
            "uploading": 0,
            "queued": 0,
            "failed": 0,
            "cancelled": 0,
        }
        today = datetime.now(UTC).date()
        trend_keys = [(today - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
        trend: dict[str, dict[str, Any]] = {
            k: {"date": k, "published": 0, "total": 0} for k in trend_keys
        }

        for j in jobs:
            st = str(j["status"])
            plat = str(j["platform"])
            if st in counts:
                counts[st] += 1
            pb = per_platform.setdefault(
                plat, {"total": 0, "published": 0, "scheduled": 0, "failed": 0}
            )
            pb["total"] += 1
            day = str(j["created_at"])[:10]
            if day in trend:
                trend[day]["total"] += 1
            if st == "published":
                pb["published"] += 1
                pday = str(j["updated_at"])[:10]
                if pday in trend:
                    trend[pday]["published"] += 1
            elif st in {"scheduled", "queued", "uploading"}:
                pb["scheduled"] += 1
            elif st == "failed":
                pb["failed"] += 1

            key = f"{plat}:{j['account_id']}"
            ab = per_account.setdefault(
                key,
                {
                    "platform": plat,
                    "account_id": str(j["account_id"]),
                    "display_name": str(j["account_name"] or j["account_id"]),
                    "total": 0,
                    "published": 0,
                    "scheduled": 0,
                    "failed": 0,
                    "last_published_at": None,
                },
            )
            ab["total"] += 1
            if st == "published":
                ab["published"] += 1
                ts = str(j["updated_at"])
                if not ab["last_published_at"] or ts > ab["last_published_at"]:
                    ab["last_published_at"] = ts
            elif st in {"scheduled", "queued", "uploading"}:
                ab["scheduled"] += 1
            elif st == "failed":
                ab["failed"] += 1

        account_list = []
        for ab in per_account.values():
            denom = ab["published"] + ab["failed"]
            ab["success_rate"] = round((ab["published"] / denom) * 100) if denom > 0 else 100
            account_list.append(ab)
        account_list.sort(key=lambda x: (x["platform"], -x["published"], x["display_name"].lower()))

        denom_all = counts["published"] + counts["failed"]
        success_rate = round((counts["published"] / denom_all) * 100) if denom_all > 0 else 100
        return {
            "summary": {
                **counts,
                "connected_accounts": len(account_list),
                "success_rate": success_rate,
            },
            "platforms": per_platform,
            "trend_7d": list(trend.values()),
            "accounts": account_list,
        }

    @app.post("/api/schedule/create")
    async def schedule_create(body: ScheduleCreatePayload) -> dict[str, Any]:
        """Create one scheduled multi-platform post group (YT + FB Pages + TikTok)."""
        if not body.youtube and not body.facebook_pages and not body.tiktok:
            raise HTTPException(
                status_code=400,
                detail="Select at least one platform (YouTube, Facebook Page, or TikTok).",
            )
        sched_utc = (
            None
            if body.post_now
            else _validate_schedule_time(body.scheduled_at, allow_past=False)
        )
        base_video = Path(body.video_path)
        needs_base_video = (
            body.youtube is not None
            or body.tiktok is not None
            or any(not p.video_path for p in body.facebook_pages)
        )
        if needs_base_video:
            base_video = _safe_video_path(body.video_path)

        # Validate TikTok Direct Post compliance UP FRONT before scheduling!
        if body.tiktok is not None:
            try:
                ci_resp = await broker.fetch_tiktok_creator_info(body.tiktok.open_id)
            except BrokerError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            creator_info = ci_resp.get("creator_info") or {}
            errs = validate_tiktok_direct_post_options(body.tiktok.options, creator_info)
            if errs:
                raise HTTPException(status_code=400, detail="; ".join(errs))

        group_id = str(uuid4())
        created_jobs: list[dict[str, Any]] = []

        if body.youtube is not None:
            yt_title = (body.youtube.title or body.title).strip()
            yt_raw_desc = (
                body.youtube.description
                if body.youtube.description is not None
                else body.description
            )
            yt_desc = compose_caption("", yt_raw_desc, body.hashtags)
            created_jobs.append(
                queue.create_job(
                    platform="youtube",
                    account_id=body.youtube.channel_id,
                    account_name=body.youtube.channel_name or body.youtube.channel_id,
                    video_path=str(base_video),
                    title=yt_title,
                    caption=yt_desc,
                    options={
                        "privacy_status": body.youtube.privacy_status,
                        "made_for_kids": body.youtube.made_for_kids,
                        "ai_generated": body.youtube.ai_generated,
                    },
                    scheduled_at=sched_utc,
                    group_id=group_id,
                )
            )

        for pg in body.facebook_pages:
            pv = _safe_video_path(pg.video_path) if pg.video_path else base_video
            p_title = (pg.title or body.title).strip()
            p_desc = pg.description if pg.description is not None else body.description
            p_tags = pg.hashtags if pg.hashtags is not None else body.hashtags
            caption = compose_caption(p_title, p_desc, p_tags)
            created_jobs.append(
                queue.create_job(
                    platform="facebook",
                    account_id=pg.page_id,
                    account_name=pg.page_name or pg.page_id,
                    video_path=str(pv),
                    title=p_title,
                    caption=caption,
                    options={"publish_state": pg.publish_state},
                    scheduled_at=sched_utc,
                    group_id=group_id,
                )
            )

        if body.tiktok is not None:
            tt_title = body.tiktok.options.title or body.title
            tt_opts = body.tiktok.options.model_copy(update={"title": tt_title})
            created_jobs.append(
                queue.create_job(
                    platform="tiktok",
                    account_id=body.tiktok.open_id,
                    account_name=body.tiktok.account_name or body.tiktok.open_id,
                    video_path=str(base_video),
                    title=tt_title,
                    caption=tt_title,
                    options=tt_opts.model_dump(mode="json"),
                    scheduled_at=sched_utc,
                    group_id=group_id,
                )
            )

        if sched_utc is None:
            # Execute immediately via scheduler tick!
            executed = await run_scheduler_once()
            return {
                "group_id": group_id,
                "scheduled_at": None,
                "jobs": created_jobs,
                "executed": executed,
            }
        return {
            "group_id": group_id,
            "scheduled_at": sched_utc,
            "jobs": created_jobs,
        }

    @app.post("/api/schedule/run-due")
    async def schedule_run_due() -> dict[str, Any]:
        results = await run_scheduler_once()
        return {"ran": len(results), "results": results}

    @app.patch("/api/jobs/{job_id}/reschedule")
    async def reschedule_job(job_id: str, body: ReschedulePayload) -> dict[str, Any]:
        sched_utc = _validate_schedule_time(body.scheduled_at, allow_past=False)
        try:
            updated = queue.reschedule_job(job_id, sched_utc)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if sched_utc is None:
            await run_scheduler_once()
        return {"job": updated}

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str) -> dict[str, Any]:
        try:
            updated = queue.cancel_job(job_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"job": updated}

    @app.post("/api/post/facebook-batch")
    async def post_facebook_batch(body: FacebookBatchPayload) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        group_id = str(uuid4())
        for item in body.items:
            vpath = Path(item.video_path)
            if not vpath.is_file():
                results.append({"page_id": item.page_id, "ok": False, "error": "Video not found."})
                continue
            sched_utc = _validate_schedule_time(item.scheduled_at, allow_past=False)
            caption = compose_caption(item.title, item.description, item.hashtags)
            job = queue.create_job(
                platform="facebook",
                account_id=item.page_id,
                account_name=item.page_name or item.page_id,
                video_path=str(vpath),
                title=item.title,
                caption=caption,
                options={"publish_state": item.publish_state},
                scheduled_at=sched_utc,
                group_id=group_id,
            )
            if sched_utc is not None:
                results.append(
                    {
                        "page_id": item.page_id,
                        "ok": True,
                        "scheduled": True,
                        "scheduled_at": sched_utc,
                        "job_id": job["id"],
                    }
                )
                continue
            queue.transition(job["id"], "uploading", "Fetching short-lived Page token.")
            out = await _execute_job(job, queue=queue, broker=broker, http_up=http_up)
            results.append({"page_id": item.page_id, **out})
        return {"results": results}

    @app.post("/api/post/youtube")
    async def post_youtube(body: YouTubePostPayload) -> dict[str, Any]:
        vpath = Path(body.video_path)
        if not vpath.is_file():
            raise HTTPException(status_code=400, detail="Video file not found.")
        sched_utc = _validate_schedule_time(body.scheduled_at, allow_past=False)
        job = queue.create_job(
            platform="youtube",
            account_id=body.channel_id,
            account_name=body.channel_name or body.channel_id,
            video_path=str(vpath),
            title=body.title,
            caption=body.description,
            options={
                "privacy_status": body.privacy_status,
                "made_for_kids": body.made_for_kids,
                "ai_generated": body.ai_generated,
            },
            scheduled_at=sched_utc,
        )
        if sched_utc is not None:
            return {"ok": True, "scheduled": True, "scheduled_at": sched_utc, "job_id": job["id"]}
        queue.transition(job["id"], "uploading", "Fetching short-lived YouTube access token.")
        out = await _execute_job(job, queue=queue, broker=broker, http_up=http_up)
        if not out.get("ok"):
            raise HTTPException(status_code=502, detail=str(out.get("error") or "Upload failed"))
        return out

    @app.post("/api/post/tiktok-direct")
    async def post_tiktok_direct(body: TikTokPostPayload) -> dict[str, Any]:
        vpath = Path(body.video_path)
        if not vpath.is_file():
            raise HTTPException(status_code=400, detail="Video file not found.")
        sched_utc = _validate_schedule_time(body.scheduled_at, allow_past=False)
        try:
            ci_resp = await broker.fetch_tiktok_creator_info(body.open_id)
        except BrokerError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        creator_info = ci_resp.get("creator_info") or {}
        errors = validate_tiktok_direct_post_options(body.options, creator_info)
        if errors:
            raise HTTPException(status_code=400, detail="; ".join(errors))

        job = queue.create_job(
            platform="tiktok",
            account_id=body.open_id,
            account_name=body.account_name or body.open_id,
            video_path=str(vpath),
            title=body.options.title,
            caption=body.options.title,
            options=body.options.model_dump(mode="json"),
            scheduled_at=sched_utc,
        )
        if sched_utc is not None:
            return {"ok": True, "scheduled": True, "scheduled_at": sched_utc, "job_id": job["id"]}
        queue.transition(job["id"], "uploading", "Fetching short-lived TikTok access token.")
        out = await _execute_job(job, queue=queue, broker=broker, http_up=http_up)
        if not out.get("ok"):
            raise HTTPException(status_code=502, detail=str(out.get("error") or "Upload failed"))
        return out

    return app


def main() -> None:
    import uvicorn

    port = int(os.getenv("DAVIN_DESKTOP_PORT", "8766"))
    uvicorn.run(create_desktop_app(), host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":
    main()
