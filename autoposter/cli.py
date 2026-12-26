"""Command-line interface covering Phases 0 through 4A."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import threading
import webbrowser
from collections.abc import Sequence
from pathlib import Path

from autoposter.auth.oauth import OAuthStateManager, wait_for_oauth_callback
from autoposter.auth.token_store import TokenStore
from autoposter.config import Settings, is_loopback_host
from autoposter.core.models import (
    AddResult,
    JobStatus,
    Platform,
    PostDetail,
    PostSource,
)
from autoposter.core.recovery import EngineLockError
from autoposter.core.safety import is_safe_mode
from autoposter.core.schedule import SystemClock, format_utc, to_display_tz
from autoposter.core.service import (
    ValidationFailureError,
    add_post_from_sidecar,
    cancel_job,
    create_backup,
    generate_api_key,
    initialize_database,
    list_posts,
    run_doctor,
    show_post,
)
from autoposter.core.worker import Worker
from autoposter.db import repo
from autoposter.db.connection import backup_db
from autoposter.logging_setup import configure_logging, reconfigure_stdio_utf8
from autoposter.media.probe import ProbeError, probe_media
from autoposter.notify.base import MultiNotifier
from autoposter.notify.console import ConsoleNotifier
from autoposter.notify.telegram import TelegramNotifier
from autoposter.notify.toast import WindowsToastNotifier
from autoposter.paths import data_paths, is_network_path
from autoposter.uploaders.facebook import FacebookUploader, build_facebook_auth_url
from autoposter.uploaders.registry import build_uploaders
from autoposter.uploaders.tiktok import TikTokUploader, build_tiktok_auth_url
from autoposter.uploaders.youtube import YouTubeUploader, build_youtube_auth_url


def _print_post_detail(detail: PostDetail, tz_name: str) -> None:
    p = detail.post
    print(f"Post ID:       {p.id}")
    print(f"Title:         {p.title}")
    print(f"Source:        {p.source.value}")
    print(f"Video path:    {p.video_path}")
    print(f"Video size:    {p.video_size:,} bytes")
    print(f"SHA-256:       {p.video_sha256}")
    if p.thumbnail_path:
        print(f"Thumbnail:     {p.thumbnail_path}")
    print(f"Description:   {p.description}")
    print(f"Hashtags:      {', '.join(p.hashtags) if p.hashtags else '(none)'}")
    print(f"Privacy:       {p.privacy.value}")
    print(f"AI generated:  {'yes' if p.ai_generated else 'no'}")
    if p.scheduled_at:
        print(f"Scheduled:     {p.scheduled_at} ({to_display_tz(p.scheduled_at, tz_name)})")
    else:
        print("Scheduled:     ASAP")
    if p.probe is not None:
        m = p.probe
        short_note = m.short_prediction.reason if m.short_prediction else "unknown"
        print(
            f"Media:         {m.width}x{m.height} rot={m.rotation_degrees}deg "
            f"dur={m.duration_seconds}s fps={m.fps} "
            f"v={m.video_codec} a={m.audio_codec} container={m.container_format}"
        )
        print(f"Short check:   {short_note}")
    print("Targets:")
    for t in detail.targets:
        reason = f" ({t.pause_reason})" if t.pause_reason else ""
        dry = " [DRY-RUN]" if t.dry_run else ""
        print(
            f"  - {t.platform.value} [{t.id}] status={t.status.value}{reason}{dry} "
            f"requested={p.privacy.value} effective={t.effective_privacy or '-'}"
        )
        for ev in detail.events_by_target.get(t.id, []):
            from_s = ev.from_status or "-"
            to_s = ev.to_status or "-"
            print(f"      * {ev.at} [{from_s} -> {to_s}] {ev.message}")


def _print_dry_run(result: AddResult) -> None:
    print("DRY RUN - nothing saved to database and no network request sent.")
    for plan in result.plans:
        print("")
        print(f"=== Target: {plan.platform.value} ({plan.account_label}) ===")
        print(f"Safe Mode:         {'ON' if plan.safe_mode else 'OFF'}")
        print(f"Requested privacy: {plan.requested_privacy}")
        print(f"Effective privacy: {plan.effective_privacy}")
        print("Endpoints:")
        for ep in plan.endpoints:
            print(f"  - {ep}")
        print("Chunk plan:")
        print(f"  {json.dumps(plan.chunk_plan, ensure_ascii=False)}")
        print("Request body (redacted):")
        print(json.dumps(plan.request_body, ensure_ascii=False, indent=2))
        if plan.issues:
            print("Issues:")
            for issue in plan.issues:
                print(f"  - [{issue.level.value.upper()}] {issue.code}: {issue.message}")


async def _run_auth(
    settings: Settings,
    platform: str,
    *,
    with_comments: bool = False,
    with_business: bool = False,
    rerequest: bool = False,
) -> int:
    db_path, _ = initialize_database(settings)
    store = TokenStore(db_path)
    clock = SystemClock()
    now_utc = format_utc(clock.now())
    states = OAuthStateManager(clock=clock)

    if platform == "youtube":
        if not settings.youtube_client_id or not settings.youtube_client_secret:
            print("Set YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET in .env first.", file=sys.stderr)
            return 1
        redirect_uri = f"http://127.0.0.1:{settings.web_port}/oauth/youtube/callback"
        state, pending = states.issue("youtube", redirect_uri)
        auth_url = build_youtube_auth_url(
            client_id=settings.youtube_client_id,
            redirect_uri=redirect_uri,
            state=state,
            code_verifier=pending.code_verifier,
        )
        code, used = await wait_for_oauth_callback(
            platform="youtube",
            host="127.0.0.1",
            port=settings.web_port,
            state_manager=states,
            auth_url=auth_url,
        )
        yt = YouTubeUploader(settings, store, clock=clock)
        try:
            info = await yt.exchange_code(
                code=code, redirect_uri=used.redirect_uri, code_verifier=used.code_verifier
            )
        finally:
            await yt.aclose()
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
        print(f"Connected YouTube channel: {acc.display_name} ({acc.external_id})")
        return 0

    if platform == "facebook":
        if (
            not settings.meta_app_id
            or not settings.meta_app_secret
            or not settings.meta_graph_version
        ):
            print(
                "Set META_APP_ID, META_APP_SECRET, and META_GRAPH_VERSION in .env first.",
                file=sys.stderr,
            )
            return 1
        host = settings.meta_redirect_host
        redirect_uri = f"http://{host}:{settings.web_port}/oauth/facebook/callback"
        state, _ = states.issue("facebook", redirect_uri)
        auth_url = build_facebook_auth_url(
            app_id=settings.meta_app_id,
            graph_version=settings.meta_graph_version,
            redirect_uri=redirect_uri,
            state=state,
            include_comments=with_comments,
            include_business=with_business,
            rerequest=rerequest,
        )
        code, used = await wait_for_oauth_callback(
            platform="facebook",
            host="127.0.0.1",
            port=settings.web_port,
            state_manager=states,
            auth_url=auth_url,
        )
        fb = FacebookUploader(settings, store, clock=clock)
        try:
            ll = await fb.exchange_code_for_long_lived_user_token(
                code=code, redirect_uri=used.redirect_uri
            )
            pages = await fb.list_pages(ll["access_token"], include_business=with_business)
        finally:
            await fb.aclose()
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
            print(f"Connected Facebook Page: {acc.display_name} ({acc.external_id})")
        print("Reminder: Development Mode posts are visible only to app roles.")
        return 0

    if platform == "tiktok":
        if not settings.tiktok_client_key or not settings.tiktok_client_secret:
            print("Set TIKTOK_CLIENT_KEY and TIKTOK_CLIENT_SECRET in .env first.", file=sys.stderr)
            return 1
        redirect_uri = f"http://127.0.0.1:{settings.web_port}/oauth/tiktok/callback"
        state, pending = states.issue("tiktok", redirect_uri)
        auth_url = build_tiktok_auth_url(
            client_key=settings.tiktok_client_key,
            redirect_uri=redirect_uri,
            state=state,
            code_verifier=pending.code_verifier,
            include_direct_post=settings.tiktok_direct_post_enabled,
        )
        code, used = await wait_for_oauth_callback(
            platform="tiktok",
            host="127.0.0.1",
            port=settings.web_port,
            state_manager=states,
            auth_url=auth_url,
        )
        tt = TikTokUploader(settings, store, clock=clock)
        try:
            info = await tt.exchange_code(
                code=code, redirect_uri=used.redirect_uri, code_verifier=used.code_verifier
            )
        finally:
            await tt.aclose()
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
        print(f"Connected TikTok account: {acc.display_name} ({acc.external_id})")
        print("Note: Draft-to-inbox is recommended; personal tools are excluded from audit.")
        return 0

    print(f"Unknown platform: {platform}", file=sys.stderr)
    return 1


async def _run_live_test(
    settings: Settings, platform: str, video_file: Path, meta: Path | None
) -> int:
    """User-triggered live test: forces private/draft and asks for explicit YES."""
    db_path, _ = initialize_database(settings)
    paths = data_paths(settings.resolved_data_dir)
    if meta is not None:
        meta_path = meta
        cleanup = False
    else:
        forced_privacy = "private" if platform == "youtube" else "draft"
        target_cfg = (
            {"made_for_kids": False}
            if platform == "youtube"
            else (
                {"mode": "reel"}
                if platform == "facebook"
                else {"mode": "draft", "caption": "Test"}
            )
        )
        sidecar = {
            "schema_version": 1,
            "title": f"Autoposter live test ({platform})",
            "description": "Safe private/draft test upload.",
            "privacy": forced_privacy,
            "ai_generated": False,
            "targets": {platform: target_cfg},
        }
        meta_path = paths.diagnostics_dir / f"live-test-{platform}.json"
        meta_path.write_text(json.dumps(sidecar, ensure_ascii=False), encoding="utf-8")
        cleanup = True

    try:
        # Force dry-run preview first.
        preview = await add_post_from_sidecar(settings, video_file, meta_path, dry_run=True)
        _print_dry_run(preview)
        for plan in preview.plans:
            if plan.platform == Platform.YOUTUBE and plan.effective_privacy != "private":
                print("Refused: live-test for YouTube must be private.", file=sys.stderr)
                return 1
            if plan.platform == Platform.FACEBOOK and plan.effective_privacy != "DRAFT":
                print("Refused: live-test for Facebook must be DRAFT.", file=sys.stderr)
                return 1
            if plan.platform == Platform.TIKTOK and plan.effective_privacy != "inbox":
                print("Refused: live-test for TikTok must be inbox draft.", file=sys.stderr)
                return 1

        answer = input("\nType YES to queue and upload this private/draft test now: ").strip()
        if answer != "YES":
            print("Cancelled. Nothing was uploaded.")
            return 0

        added = await add_post_from_sidecar(settings, video_file, meta_path, source=PostSource.CLI)
        assert added.post_detail is not None
        store = TokenStore(db_path)
        uploaders = build_uploaders(settings, store, db_path)
        worker = Worker(
            settings,
            db_path,
            lock_path=paths.lock_path,
            token_store=store,
            uploaders=uploaders,
        )
        await worker.run_forever(stop_after_idle=True)
        final = show_post(settings, added.post_detail.post.id)
        if final is not None:
            _print_post_detail(final, settings.display_tz)
        return 0
    finally:
        if cleanup:
            meta_path.unlink(missing_ok=True)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autoposter",
        description="Local video auto-poster (YouTube, Facebook Pages, TikTok).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Check Python, ffprobe, disk, profile, keyring, tzdata, UTF-8.")
    sub.add_parser("init-db", help="Initialize SQLite WAL database on local disk.")
    sub.add_parser("gen-key", help="Generate a random API_KEY (32+ chars).")
    sub.add_parser("accounts", help="List connected accounts and status.")

    p_serve = sub.add_parser("serve", help="Run web dashboard, worker, and watch folder.")
    p_serve.add_argument("--open-browser", action="store_true", help="Open browser on start.")

    p_worker = sub.add_parser("run-worker", help="Run the upload worker without the web UI.")
    p_worker.add_argument("--once", action="store_true", help="Process due jobs then exit.")

    p_auth = sub.add_parser("auth", help="Connect a platform account via OAuth.")
    p_auth.add_argument("platform", choices=["youtube", "facebook", "tiktok"])
    p_auth.add_argument(
        "--with-comments",
        action="store_true",
        help="Request pages_manage_engagement for Facebook first comments.",
    )
    p_auth.add_argument(
        "--with-business",
        action="store_true",
        help="Request business_management to discover Meta Business Portfolio Pages.",
    )
    p_auth.add_argument(
        "--rerequest",
        action="store_true",
        help="Force Facebook OAuth dialog to re-prompt page selection (auth_type=rerequest).",
    )

    p_probe = sub.add_parser("probe", help="Inspect a video file with ffprobe.")
    p_probe.add_argument("file", type=Path, help="Path to video file.")

    p_add = sub.add_parser("add", help="Validate and queue (or dry-run) a video + JSON sidecar.")
    p_add.add_argument("file", type=Path, help="Path to video file.")
    p_add.add_argument("--meta", required=True, type=Path, help="Path to sidecar JSON file.")
    p_add.add_argument("--dry-run", action="store_true", help="Print plan only; do not save.")

    p_list = sub.add_parser("list", help="List posts in the queue.")
    p_list.add_argument(
        "--status",
        choices=[s.value for s in JobStatus],
        default=None,
        help="Filter posts having at least one target in this status.",
    )
    p_list.add_argument("--limit", type=int, default=50, help="Maximum posts to display.")

    p_show = sub.add_parser("show", help="Show full details for a post ID or target ID.")
    p_show.add_argument("id", help="Post ID or target ID.")

    p_cancel = sub.add_parser("cancel", help="Skip waiting targets for a post ID or target ID.")
    p_cancel.add_argument("id", help="Post ID or target ID.")

    p_retry = sub.add_parser("retry", help="Manually retry a failed or paused target.")
    p_retry.add_argument("id", help="Target ID.")

    p_confirm = sub.add_parser("confirm", help="Confirm a paused_user_action target.")
    p_confirm.add_argument("id", help="Target ID.")
    p_confirm.add_argument(
        "--mark-published",
        action="store_true",
        help="Mark a TikTok inbox draft as published after posting in the app.",
    )

    p_resolve = sub.add_parser("resolve", help="Resolve a needs_review target.")
    p_resolve.add_argument("id", help="Target ID.")
    group = p_resolve.add_mutually_exclusive_group(required=True)
    group.add_argument("--live", metavar="URL", help="Mark as live with URL.")
    group.add_argument("--repost", action="store_true", help="Reset session and re-queue.")
    group.add_argument("--skip", action="store_true", help="Skip this target.")

    p_backup = sub.add_parser("backup", help="Create a consistent SQLite online backup.")
    p_backup.add_argument("--out", type=Path, default=None, help="Destination backup file path.")

    p_restore = sub.add_parser(
        "restore", help="Restore DB from backup (backs up current DB first)."
    )
    p_restore.add_argument("backup_file", type=Path, help="Path to backup .db file.")

    p_live = sub.add_parser(
        "live-test",
        help="Run a user-confirmed private/draft live test upload.",
    )
    p_live.add_argument("platform", choices=["youtube", "facebook", "tiktok"])
    p_live.add_argument("file", type=Path, help="Video file.")
    p_live.add_argument("--meta", type=Path, default=None, help="Optional sidecar JSON.")

    return parser


def _dispatch(args: argparse.Namespace, settings: Settings) -> int:
    cmd = str(args.command)
    paths = data_paths(settings.resolved_data_dir)

    if cmd == "gen-key":
        print(generate_api_key())
        return 0

    if cmd == "doctor":
        checks = run_doctor(settings)
        all_ok = True
        for chk in checks:
            tag = "OK  " if chk.ok else "FAIL"
            print(f"[{tag}] {chk.name}: {chk.detail}")
            if not chk.ok:
                all_ok = False
                if chk.fix:
                    print(f"       Fix: {chk.fix}")
        return 0 if all_ok else 1

    if cmd == "init-db":
        db_path, created = initialize_database(settings)
        state = "initialized" if created else "already initialized"
        print(f"Database {state}: {db_path}")
        return 0

    if cmd == "accounts":
        if not paths.db_path.is_file():
            print("No database yet. Run init-db first.")
            return 0
        accs = repo.list_accounts(paths.db_path)
        if not accs:
            print("No accounts configured.")
            return 0
        for acc in accs:
            star = "*" if acc.is_default else " "
            print(
                f"{star} [{acc.id}] {acc.platform.value}: {acc.display_name} "
                f"({acc.external_id}) status={acc.status.value}"
            )
            if acc.platform == Platform.FACEBOOK:
                print("    Note: Facebook Dev Mode posts are visible only to app roles.")
        return 0

    if cmd == "auth":
        return asyncio.run(
            _run_auth(
                settings,
                str(args.platform),
                with_comments=bool(args.with_comments),
                with_business=bool(args.with_business),
                rerequest=bool(args.rerequest),
            )
        )

    if cmd == "serve":
        import uvicorn

        from autoposter.auth.oauth import silence_uvicorn_access_query_strings
        from autoposter.web.app import create_app

        silence_uvicorn_access_query_strings()
        app = create_app(settings)
        url = f"http://{settings.web_host}:{settings.web_port}/"
        if args.open_browser and is_loopback_host(settings.web_host):
            threading.Timer(0.8, lambda: webbrowser.open(url)).start()
        print(f"Starting Autoposter dashboard at {url} (Ctrl+C to stop)")
        uvicorn.run(
            app,
            host=settings.web_host,
            port=settings.web_port,
            log_level=settings.log_level.lower(),
            access_log=True,
        )
        return 0

    if cmd == "run-worker":
        db_path, _ = initialize_database(settings)
        store = TokenStore(db_path)
        notifier = MultiNotifier(
            [
                ConsoleNotifier(),
                WindowsToastNotifier(enabled=settings.notify_desktop),
                TelegramNotifier(
                    settings.telegram_bot_token.get_secret_value()
                    if settings.telegram_bot_token
                    else None,
                    settings.telegram_chat_id,
                ),
            ]
        )

        async def _notify(event: str, message: str, target: object) -> None:
            await notifier.send(event, message, target)  # type: ignore[arg-type]

        worker = Worker(
            settings,
            db_path,
            lock_path=paths.lock_path,
            token_store=store,
            uploaders=build_uploaders(settings, store, db_path),
            notifier=_notify,
        )
        try:
            asyncio.run(worker.run_forever(stop_after_idle=bool(args.once)))
        except KeyboardInterrupt:
            worker.request_stop()
            print("Worker stopped cleanly.")
        return 0

    if cmd == "probe":
        info = asyncio.run(probe_media(args.file, ffprobe_path=settings.ffprobe_path))
        print(json.dumps(info.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0

    if cmd == "add":
        result = asyncio.run(
            add_post_from_sidecar(
                settings,
                args.file,
                args.meta,
                source=PostSource.CLI,
                dry_run=bool(args.dry_run),
            )
        )
        if result.dry_run:
            _print_dry_run(result)
            return 0
        assert result.post_detail is not None
        if result.deduplicated:
            print("Duplicate idempotency key: returning existing post (no new job created).")
        elif result.duplicate_video_warning:
            print(
                "Warning: same video SHA-256 already existed. "
                "Targets were paused with duplicate_warning."
            )
        _print_post_detail(result.post_detail, settings.display_tz)
        for platform, issues in result.issues_by_platform.items():
            for issue in issues:
                print(f"[{platform.value} {issue.level.value.upper()}] {issue.message}")
        return 0

    if cmd == "list":
        status_filter = JobStatus(args.status) if args.status else None
        items = list_posts(settings, status=status_filter, limit=args.limit)
        if not items:
            print("No posts found.")
            return 0
        prod_mode = (
            bool(repo.get_setting(paths.db_path, "production_mode", False))
            if paths.db_path.is_file() and not is_network_path(paths.db_path.parent)
            else False
        )
        safe = is_safe_mode(settings, production_mode_setting=prod_mode)
        print(f"Mode: {'SAFE MODE' if safe else 'PRODUCTION'} | Posts: {len(items)}")
        for detail in items:
            p = detail.post
            summary = ", ".join(
                f"{t.platform.value}={t.status.value}({t.effective_privacy or '-'})"
                for t in detail.targets
            )
            when = to_display_tz(p.scheduled_at, settings.display_tz) if p.scheduled_at else "ASAP"
            print(f"{p.id} | {when} | {p.title} | {summary}")
        return 0

    if cmd == "show":
        shown = show_post(settings, args.id)
        if shown is None:
            print(f"No post or target found with ID '{args.id}'.", file=sys.stderr)
            return 1
        _print_post_detail(shown, settings.display_tz)
        return 0

    if cmd == "cancel":
        skipped, untouched = cancel_job(settings, args.id)
        print(f"Skipped {len(skipped)} target(s); {len(untouched)} left untouched.")
        for t in skipped:
            print(f"  - skipped {t.platform.value} [{t.id}]")
        for t in untouched:
            print(f"  - unchanged {t.platform.value} [{t.id}] (status={t.status.value})")
        return 0

    if cmd == "retry":
        updated = repo.manual_retry_target(
            paths.db_path, args.id, now_utc=format_utc(SystemClock().now())
        )
        print(f"Re-queued {updated.platform.value} [{updated.id}].")
        return 0

    if cmd == "confirm":
        updated = repo.confirm_paused_target(
            paths.db_path,
            args.id,
            now_utc=format_utc(SystemClock().now()),
            mark_published=bool(args.mark_published),
        )
        print(f"Confirmed {updated.platform.value} [{updated.id}] -> {updated.status.value}.")
        return 0

    if cmd == "resolve":
        action = "live" if args.live is not None else ("repost" if args.repost else "skip")
        updated = repo.resolve_needs_review(
            paths.db_path,
            args.id,
            action=action,
            live_url=args.live,
            now_utc=format_utc(SystemClock().now()),
        )
        print(f"Resolved {updated.platform.value} [{updated.id}] -> {updated.status.value}.")
        return 0

    if cmd == "backup":
        dest = create_backup(settings, args.out)
        print(f"Backup created via SQLite online backup API: {dest}")
        return 0

    if cmd == "restore":
        src = Path(args.backup_file)
        if not src.is_file():
            print(f"Backup file not found: {src}", file=sys.stderr)
            return 1
        if paths.db_path.is_file():
            pre_backup = create_backup(settings)
            print(f"Saved pre-restore safety backup: {pre_backup}")
        backup_db(src, paths.db_path)
        print(f"Restored database from {src} -> {paths.db_path}")
        print(
            "Note: if this backup came from another PC, stored OAuth tokens cannot decrypt "
            "with this PC's keyring key — reconnect each account."
        )
        return 0

    if cmd == "live-test":
        return asyncio.run(_run_live_test(settings, str(args.platform), args.file, args.meta))

    print(f"Unknown command: {cmd}", file=sys.stderr)
    return 2


def main(argv: Sequence[str] | None = None) -> int:
    reconfigure_stdio_utf8()
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        settings = Settings()
    except Exception as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    paths = data_paths(settings.resolved_data_dir)
    if args.command not in {"gen-key"}:
        with contextlib.suppress(Exception):
            logs_dir = (
                paths.logs_dir
                if not is_network_path(paths.root) and paths.root.exists()
                else None
            )
            configure_logging(
                logs_dir=logs_dir,
                level=settings.log_level,
                secrets=settings.secret_values(),
                enable_console=False,
            )

    try:
        return _dispatch(args, settings)
    except (
        ValidationFailureError,
        ProbeError,
        LookupError,
        ValueError,
        FileNotFoundError,
        EngineLockError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
