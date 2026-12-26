"""Core orchestration service shared by CLI, watch folder, ingest, and UI."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import secrets
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import keyring
from pydantic import ValidationError

from autoposter.config import Settings
from autoposter.core.models import (
    AdapterKind,
    AddResult,
    FacebookTargetOptions,
    Issue,
    IssueLevel,
    JobStatus,
    MediaInfo,
    PauseReason,
    Platform,
    PostDetail,
    PostSource,
    Privacy,
    Sidecar,
    TargetRecord,
    TikTokMode,
    TikTokTargetOptions,
    UploadJob,
    UploadPlan,
    YouTubeTargetOptions,
)
from autoposter.core.safety import is_safe_mode, resolve_effective_privacy
from autoposter.core.schedule import Clock, SystemClock, format_utc
from autoposter.db import repo
from autoposter.db.connection import backup_db, init_db
from autoposter.hardware import detect_hardware, resolve_profile
from autoposter.media.probe import probe_media
from autoposter.media.rules import validate_target_offline
from autoposter.media.stream import MIB
from autoposter.paths import (
    data_paths,
    ensure_data_dirs,
    ensure_local_data_dir,
    find_binary,
    free_disk_mb,
    is_network_path,
)
from autoposter.uploaders.base import BaseUploader, build_offline_plan


class ValidationFailureError(ValueError):
    """Raised when sidecar or media validation rejects a job."""

    def __init__(
        self,
        message: str,
        *,
        issues_by_platform: dict[Platform, list[Issue]] | None = None,
    ) -> None:
        super().__init__(message)
        self.issues_by_platform = issues_by_platform or {}


@dataclass(frozen=True, slots=True)
class DoctorCheck:
    name: str
    ok: bool
    detail: str
    fix: str | None = None


def generate_api_key() -> str:
    """Return a cryptographically strong key of at least 32 characters."""
    return secrets.token_urlsafe(32)


def hash_file_sha256(path: Path, *, chunk_size: int = MIB) -> str:
    """Compute SHA-256 of a file using bounded 1 MiB reads."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            block = fh.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _format_pydantic_error(exc: ValidationError) -> str:
    lines: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "(root)"
        lines.append(f"  - {loc}: {err['msg']}")
    return "Invalid sidecar metadata:\n" + "\n".join(lines)


def load_sidecar(meta_path: Path) -> Sidecar:
    """Read UTF-8 (BOM-tolerant) JSON sidecar and validate strictly with Pydantic."""
    if not meta_path.is_file():
        raise ValidationFailureError(f"Metadata file not found: {meta_path}")
    try:
        raw_text = meta_path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationFailureError(
            f"Metadata file '{meta_path.name}' is not valid UTF-8: {exc}"
        ) from exc

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValidationFailureError(
            f"Metadata file '{meta_path.name}' is not valid JSON "
            f"(line {exc.lineno}, column {exc.colno}): {exc.msg}"
        ) from exc

    try:
        return Sidecar.model_validate(payload)
    except ValidationError as exc:
        raise ValidationFailureError(_format_pydantic_error(exc)) from exc


def compute_idempotency_key(
    video_sha256: str,
    sidecar: Sidecar,
    scheduled_utc: str | None,
) -> str:
    """Compute explicit or deterministic SHA-256 idempotency key."""
    if sidecar.idempotency_key is not None:
        return sidecar.idempotency_key
    canonical = json.dumps(
        {
            "video_sha256": video_sha256,
            "targets": sidecar.targets.model_dump(mode="json", exclude_none=True),
            "scheduled_at": scheduled_utc,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _resolve_thumbnail(video_path: Path, thumbnail_name: str | None) -> Path | None:
    if thumbnail_name is None:
        return None
    candidate = video_path.parent / thumbnail_name
    if candidate.resolve().parent != video_path.parent.resolve():
        raise ValidationFailureError(
            f"Thumbnail '{thumbnail_name}' resolves outside the video folder."
        )
    if not candidate.is_file():
        raise ValidationFailureError(
            f"Thumbnail file not found next to video: {candidate}"
        )
    return candidate


def _extract_target_fields(
    platform: Platform,
    opts_model: YouTubeTargetOptions | FacebookTargetOptions | TikTokTargetOptions,
) -> tuple[str | None, str | None, TikTokMode, dict[str, Any]]:
    account_ext = opts_model.account
    target_privacy: str | None = None
    tiktok_mode = TikTokMode.DRAFT
    if isinstance(opts_model, (YouTubeTargetOptions, FacebookTargetOptions)):
        target_privacy = opts_model.privacy.value if opts_model.privacy is not None else None
    elif isinstance(opts_model, TikTokTargetOptions):
        tiktok_mode = opts_model.mode
    return (
        account_ext,
        target_privacy,
        tiktok_mode,
        opts_model.model_dump(mode="json", exclude_none=True),
    )


def _ensure_db_initialized(settings: Settings, clock: Clock) -> Path:
    paths = data_paths(settings.resolved_data_dir)
    ensure_local_data_dir(paths.root)
    ensure_data_dirs(paths)
    if not paths.db_path.is_file():
        init_db(paths.db_path, format_utc(clock.now()))
    return paths.db_path


async def add_post_from_sidecar(
    settings: Settings,
    video_path: Path,
    meta_path: Path,
    *,
    source: PostSource = PostSource.CLI,
    dry_run: bool = False,
    clock: Clock | None = None,
    uploaders: dict[Platform, BaseUploader] | None = None,
) -> AddResult:
    """Validate, probe, apply Safe Mode, dry-run or persist a post and its targets."""
    active_clock = clock or SystemClock()
    now_utc = format_utc(active_clock.now())
    sidecar = load_sidecar(meta_path)

    if not video_path.is_file():
        raise ValidationFailureError(f"Video file not found: {video_path}")
    video_size = video_path.stat().st_size
    if video_size <= 0:
        raise ValidationFailureError(f"Video file is empty (0 bytes): {video_path}")

    thumb_path = _resolve_thumbnail(video_path, sidecar.thumbnail)
    media: MediaInfo = await probe_media(video_path, ffprobe_path=settings.ffprobe_path)

    paths = data_paths(settings.resolved_data_dir)
    production_mode = False
    if paths.db_path.is_file() and not is_network_path(paths.root):
        production_mode = bool(repo.get_setting(paths.db_path, "production_mode", False))
    safe_mode = is_safe_mode(settings, production_mode_setting=production_mode)
    profile = resolve_profile(settings)
    scheduled_utc = format_utc(sidecar.scheduled_at) if sidecar.scheduled_at is not None else None

    issues_by_platform: dict[Platform, list[Issue]] = {}
    plans: list[UploadPlan] = []
    target_specs: list[dict[str, Any]] = []
    errors_found: list[str] = []

    for platform, raw_opts in sidecar.targets.configured_platforms():
        assert isinstance(
            raw_opts, (YouTubeTargetOptions, FacebookTargetOptions, TikTokTargetOptions)
        )
        account_ext, target_privacy, tiktok_mode, options_dict = _extract_target_fields(
            platform, raw_opts
        )
        effective_privacy, safety_issues = resolve_effective_privacy(
            platform,
            sidecar.privacy,
            safe_mode=safe_mode,
            target_privacy=target_privacy,
            tiktok_mode=tiktok_mode,
        )
        rule_issues = validate_target_offline(platform, sidecar, media, settings)
        combined_issues = [*safety_issues, *rule_issues]

        account_label = (
            f"{platform.value}:{account_ext}" if account_ext else f"default {platform.value}"
        )
        job_preview = UploadJob(
            target_id="dry-run",
            post_id="dry-run",
            platform=platform,
            account_id=0,
            account_external_id=account_ext or "default",
            account_display_name=account_label,
            video_path=video_path,
            video_size=video_size,
            thumbnail_path=thumb_path,
            title=sidecar.title,
            description=sidecar.description,
            hashtags=sidecar.hashtags,
            requested_privacy=Privacy(target_privacy) if target_privacy else sidecar.privacy,
            target_privacy=target_privacy,
            effective_privacy=effective_privacy,
            ai_generated=sidecar.ai_generated,
            safe_mode=safe_mode,
            scheduled_at=scheduled_utc,
            options=options_dict,
            dry_run=dry_run or settings.dry_run,
            chunk_size_mb=profile.chunk_size_mb,
        )

        uploader = uploaders.get(platform) if uploaders else None
        if uploader is not None:
            combined_issues.extend(uploader.validate(job_preview, media))
            plan = uploader.plan(job_preview, media)
            plan = plan.model_copy(update={"issues": combined_issues})
        else:
            plan = build_offline_plan(
                job_preview,
                media,
                meta_graph_version=settings.meta_graph_version,
                issues=combined_issues,
            )

        issues_by_platform[platform] = combined_issues
        plans.append(plan)

        for issue in combined_issues:
            if issue.level == IssueLevel.ERROR:
                errors_found.append(f"[{platform.value}] {issue.message}")

        target_status = JobStatus.DRAFT if (dry_run or settings.dry_run) else JobStatus.QUEUED
        pause_reason: str | None = None
        if (
            not (dry_run or settings.dry_run)
            and platform == Platform.TIKTOK
            and tiktok_mode == TikTokMode.DIRECT
            and not bool(options_dict.get("direct_consent_accepted"))
        ):
            target_status = JobStatus.PAUSED_USER_ACTION
            pause_reason = PauseReason.TIKTOK_DIRECT_CONSENT.value

        target_specs.append(
            {
                "id": str(uuid4()),
                "platform": platform.value,
                "account_ext": account_ext,
                "adapter": AdapterKind.OFFICIAL.value,
                "options": options_dict,
                "dry_run": dry_run or settings.dry_run,
                "effective_privacy": effective_privacy,
                "status": target_status.value,
                "pause_reason": pause_reason,
                "event_message": (
                    "Created in dry-run mode (no upload will be sent)."
                    if settings.dry_run
                    else (
                        "Paused awaiting TikTok direct-post consent in UI."
                        if pause_reason == PauseReason.TIKTOK_DIRECT_CONSENT.value
                        else f"Queued from {source.value} (effective privacy: {effective_privacy})."
                    )
                ),
                "event_data": {
                    "requested_privacy": job_preview.requested_privacy.value,
                    "effective_privacy": effective_privacy,
                    "safe_mode": safe_mode,
                    "issues": [issue.model_dump(mode="json") for issue in combined_issues],
                },
            }
        )

    if errors_found:
        raise ValidationFailureError(
            "Validation failed; nothing was queued:\n"
            + "\n".join(f"  - {msg}" for msg in errors_found),
            issues_by_platform=issues_by_platform,
        )

    if dry_run:
        return AddResult(
            dry_run=True,
            post_detail=None,
            plans=plans,
            issues_by_platform=issues_by_platform,
        )

    db_path = _ensure_db_initialized(settings, active_clock)
    video_sha256 = await asyncio.to_thread(hash_file_sha256, video_path)
    idempotency_key = compute_idempotency_key(video_sha256, sidecar, scheduled_utc)

    # Check if the exact idempotency key already exists before inserting.
    existing_same_key = repo.get_post_by_idempotency_key(db_path, idempotency_key)
    if existing_same_key is not None:
        existing_detail = repo.get_post_detail(db_path, existing_same_key.id)
        assert existing_detail is not None
        return AddResult(
            dry_run=False,
            post_detail=existing_detail.model_copy(update={"deduplicated": True}),
            plans=plans,
            issues_by_platform=issues_by_platform,
            deduplicated=True,
        )

    # Identical video_sha256 with a new key is paused atomically inside create_post_with_targets.
    detail, deduplicated = repo.create_post_with_targets(
        db_path,
        post_id=str(uuid4()),
        idempotency_key=idempotency_key,
        source=source,
        video_path=str(video_path),
        video_sha256=video_sha256,
        video_size=video_size,
        thumbnail_path=str(thumb_path) if thumb_path is not None else None,
        title=sidecar.title,
        description=sidecar.description,
        hashtags=sidecar.hashtags,
        privacy=sidecar.privacy,
        ai_generated=sidecar.ai_generated,
        probe=media,
        scheduled_at=scheduled_utc,
        targets_spec=target_specs,
        now_utc=now_utc,
    )
    return AddResult(
        dry_run=False,
        post_detail=detail,
        plans=plans,
        issues_by_platform=issues_by_platform,
        deduplicated=deduplicated,
        duplicate_video_warning=detail.duplicate_video_warning,
    )


def initialize_database(settings: Settings, *, clock: Clock | None = None) -> tuple[Path, bool]:
    active_clock = clock or SystemClock()
    paths = data_paths(settings.resolved_data_dir)
    ensure_local_data_dir(paths.root)
    ensure_data_dirs(paths)
    created = init_db(paths.db_path, format_utc(active_clock.now()))
    return paths.db_path, created


def _unique_dest_in_dir(dest_dir: Path, filename: str) -> Path:
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    idx = 2
    while True:
        alt = dest_dir / f"{stem} ({idx}){suffix}"
        if not alt.exists():
            return alt
        idx += 1


def maybe_move_post_to_posted(
    db_path: Path, post_id: str, *, now_utc: str
) -> Path | None:
    """Move video (and matching sidecar) into <parent>/Posted once all targets publish.

    Safe guards:
    - Respects `move_posted_to_folder` setting (default True).
    - Waits until EVERY non-skipped target is `published` and not `dry_run`.
    - Skips if already in a `Posted` folder or another active post needs the same file.
    - Never overwrites an existing file in `Posted/` and swallows OS lock errors safely.
    """
    import logging

    if not bool(repo.get_setting(db_path, "move_posted_to_folder", True)):
        return None
    detail = repo.get_post_detail(db_path, post_id)
    if detail is None:
        return None
    non_skipped = [t for t in detail.targets if t.status != JobStatus.SKIPPED]
    if not non_skipped:
        return None
    if any(t.status != JobStatus.PUBLISHED or t.dry_run for t in non_skipped):
        return None

    src = Path(detail.post.video_path)
    if not src.is_file() or src.parent.name.lower() == "posted":
        return None
    if repo.has_other_active_post_for_path(
        db_path, detail.post.video_path, exclude_post_id=post_id
    ):
        return None

    dest_dir = src.parent / "Posted"
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_video = _unique_dest_in_dir(dest_dir, src.name)
        shutil.move(str(src), str(dest_video))
        sidecar_src = src.with_suffix(".json")
        if sidecar_src.is_file():
            sidecar_dest = dest_video.with_suffix(".json")
            if not sidecar_dest.exists():
                with contextlib.suppress(OSError):
                    shutil.move(str(sidecar_src), str(sidecar_dest))

        # Move matching-stem <video>.txt caption file if present.
        moved_captions: list[Path] = []
        txt_src = src.with_suffix(".txt")
        if txt_src.is_file():
            txt_dest = _unique_dest_in_dir(dest_dir, dest_video.with_suffix(".txt").name)
            with contextlib.suppress(OSError):
                shutil.move(str(txt_src), str(txt_dest))
                moved_captions.append(txt_dest)

        # Also move any explicitly selected .txt caption file (full path or same-folder name).
        seen_paths: set[str] = {str(txt_src.resolve()).lower()} if txt_src.name else set()
        seen_names = {txt_src.name.lower()} if txt_src.name else set()
        for t in non_skipped:
            raw_full = t.options.get("caption_path")
            if isinstance(raw_full, str) and raw_full.strip():
                extra_full = Path(raw_full.strip())
                if (
                    extra_full.suffix.lower() == ".txt"
                    and extra_full.is_file()
                    and extra_full.parent.name.lower() != "posted"
                ):
                    norm_key = str(extra_full.resolve()).lower()
                    if norm_key not in seen_paths:
                        seen_paths.add(norm_key)
                        seen_names.add(extra_full.name.lower())
                        cap_dest_dir = extra_full.parent / "Posted"
                        with contextlib.suppress(OSError):
                            cap_dest_dir.mkdir(parents=True, exist_ok=True)
                            extra_dest = _unique_dest_in_dir(cap_dest_dir, extra_full.name)
                            shutil.move(str(extra_full), str(extra_dest))
                            moved_captions.append(extra_dest)
            raw_cap = t.options.get("caption_filename")
            if not isinstance(raw_cap, str) or not raw_cap.strip():
                continue
            cap_name = Path(raw_cap.strip()).name
            if cap_name != raw_cap.strip() or not cap_name.lower().endswith(".txt"):
                continue
            if cap_name.lower() in seen_names:
                continue
            seen_names.add(cap_name.lower())
            extra_src = src.parent / cap_name
            if extra_src.is_file():
                extra_dest = _unique_dest_in_dir(dest_dir, cap_name)
                with contextlib.suppress(OSError):
                    shutil.move(str(extra_src), str(extra_dest))
                    moved_captions.append(extra_dest)
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "Could not move posted video %s to %s: %s", src, dest_dir, exc
        )
        return None

    cap_note = f" (+ {len(moved_captions)} caption file(s))" if moved_captions else ""
    repo.update_post_video_path(
        db_path,
        post_id,
        str(dest_video),
        target_id_for_event=non_skipped[-1].id,
        event_message=f"Moved video to Posted folder: {dest_video}{cap_note}",
        now_utc=now_utc,
    )
    return dest_video


def list_posts(
    settings: Settings,
    *,
    status: JobStatus | None = None,
    limit: int = 100,
) -> list[PostDetail]:
    paths = data_paths(settings.resolved_data_dir)
    if not paths.db_path.is_file():
        return []
    return repo.list_posts(paths.db_path, status=status, limit=limit)


def show_post(settings: Settings, identifier: str) -> PostDetail | None:
    paths = data_paths(settings.resolved_data_dir)
    if not paths.db_path.is_file():
        return None
    return repo.get_post_detail(paths.db_path, identifier)


def cancel_job(
    settings: Settings,
    identifier: str,
    *,
    clock: Clock | None = None,
) -> tuple[list[TargetRecord], list[TargetRecord]]:
    active_clock = clock or SystemClock()
    paths = data_paths(settings.resolved_data_dir)
    if not paths.db_path.is_file():
        raise LookupError(f"No database found at {paths.db_path}.")
    return repo.cancel_waiting_targets(
        paths.db_path,
        identifier,
        now_utc=format_utc(active_clock.now()),
    )


def create_backup(
    settings: Settings,
    dest_path: Path | None = None,
    *,
    clock: Clock | None = None,
) -> Path:
    active_clock = clock or SystemClock()
    paths = data_paths(settings.resolved_data_dir)
    if dest_path is None:
        stamp = active_clock.now().strftime("%Y%m%dT%H%M%SZ")
        dest_path = paths.backups_dir / f"app-backup-{stamp}.db"
    return backup_db(paths.db_path, dest_path)


def run_doctor(settings: Settings) -> list[DoctorCheck]:
    """Run Phase 0 environment diagnostics with actionable fix suggestions."""
    checks: list[DoctorCheck] = []

    # 1. Python version
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 11)
    checks.append(
        DoctorCheck(
            name="python",
            ok=py_ok,
            detail=f"Python {py_ver} ({sys.executable})",
            fix=None if py_ok else "Install Python 3.11+ and recreate .venv.",
        )
    )

    # 2. ffprobe
    ffprobe_bin = find_binary("ffprobe", settings.ffprobe_path)
    if ffprobe_bin is None:
        checks.append(
            DoctorCheck(
                name="ffprobe",
                ok=False,
                detail="ffprobe not found on PATH or ./bin",
                fix=(
                    "Install ffmpeg/ffprobe on PATH, copy ffprobe.exe into ./bin, "
                    "or set FFPROBE_PATH."
                ),
            )
        )
    else:
        try:
            proc = subprocess.run(
                [str(ffprobe_bin), "-version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            output_text = proc.stdout or proc.stderr
            first_line = output_text.splitlines()[0] if output_text else ""
            ff_ok = proc.returncode == 0
            checks.append(
                DoctorCheck(
                    name="ffprobe",
                    ok=ff_ok,
                    detail=f"{ffprobe_bin} ({first_line.strip() or f'exit {proc.returncode}'})",
                    fix=None if ff_ok else "Reinstall ffmpeg/ffprobe or verify FFPROBE_PATH.",
                )
            )
        except Exception as exc:
            checks.append(
                DoctorCheck(
                    name="ffprobe",
                    ok=False,
                    detail=f"Failed to execute {ffprobe_bin}: {exc}",
                    fix="Verify ffprobe permissions and antivirus exclusions.",
                )
            )

    # 3. Local DB path
    data_dir = settings.resolved_data_dir
    net_path = is_network_path(data_dir)
    checks.append(
        DoctorCheck(
            name="data_dir_local",
            ok=not net_path,
            detail=str(data_dir),
            fix=(
                None
                if not net_path
                else "Set DATA_DIR to a local drive. SQLite WAL cannot run on SMB/network shares."
            ),
        )
    )

    # 4. Free disk space
    try:
        free_mb = free_disk_mb(data_dir)
        disk_ok = free_mb >= settings.min_free_disk_mb
        checks.append(
            DoctorCheck(
                name="disk_space",
                ok=disk_ok,
                detail=f"{free_mb:.0f} MiB free (minimum {settings.min_free_disk_mb} MiB)",
                fix=(
                    None
                    if disk_ok
                    else (
                        f"Free disk space on {data_dir.anchor or data_dir} "
                        "or adjust MIN_FREE_DISK_MB."
                    )
                ),
            )
        )
    except OSError as exc:
        checks.append(
            DoctorCheck(
                name="disk_space",
                ok=False,
                detail=f"Could not read disk space for {data_dir}: {exc}",
                fix="Verify DATA_DIR exists or points to a mounted local drive.",
            )
        )

    # 5. Hardware profile
    hw = detect_hardware()
    profile = resolve_profile(settings, hw)
    checks.append(
        DoctorCheck(
            name="hardware_profile",
            ok=True,
            detail=(
                f"profile={profile.name} (RAM={hw.ram_gib:.1f} GiB, "
                f"cores={hw.cores_for_classification}, "
                f"concurrency={profile.max_concurrent_uploads}, "
                f"chunk={profile.chunk_size_mb} MiB, ffmpeg={profile.ffmpeg_mode.value})"
            ),
        )
    )

    # 6. Keyring write/read/delete probe
    service_name = "autoposter-doctor-check"
    probe_user = f"probe-{uuid4().hex}"
    probe_val = secrets.token_urlsafe(16)
    wrote_probe = False
    try:
        keyring.set_password(service_name, probe_user, probe_val)
        wrote_probe = True
        read_back = keyring.get_password(service_name, probe_user)
        kr_ok = read_back == probe_val
        checks.append(
            DoctorCheck(
                name="keyring",
                ok=kr_ok,
                detail=(
                    f"read/write ok ({keyring.get_keyring().__class__.__name__})"
                    if kr_ok
                    else "read-back value mismatch"
                ),
                fix=(
                    None
                    if kr_ok
                    else "Verify Windows Credential Manager is enabled for your user."
                ),
            )
        )
    except Exception as exc:
        checks.append(
            DoctorCheck(
                name="keyring",
                ok=False,
                detail=f"keyring unavailable ({type(exc).__name__}: {exc})",
                fix=(
                    "Run inside an interactive Windows user session with Credential Manager "
                    "enabled (do not run as SYSTEM)."
                ),
            )
        )
    finally:
        if wrote_probe:
            with contextlib.suppress(Exception):
                keyring.delete_password(service_name, probe_user)

    # 7. Timezone database
    try:
        ZoneInfo("UTC")
        ZoneInfo(settings.display_tz)
        checks.append(
            DoctorCheck(
                name="timezone",
                ok=True,
                detail=f"UTC and {settings.display_tz} loaded via tzdata",
            )
        )
    except ZoneInfoNotFoundError as exc:
        checks.append(
            DoctorCheck(
                name="timezone",
                ok=False,
                detail=str(exc),
                fix="Install tzdata (pip install tzdata) and set a valid IANA DISPLAY_TZ.",
            )
        )

    # 8. UTF-8 stdout encoding
    out_enc = (getattr(sys.stdout, "encoding", None) or "").lower()
    utf8_ok = "utf-8" in out_enc or "utf8" in out_enc
    checks.append(
        DoctorCheck(
            name="utf8_output",
            ok=utf8_ok,
            detail=f"stdout encoding={out_enc or 'unknown'} (sample: ខ្មែរ)",
            fix=None if utf8_ok else "Run via run.bat or set PYTHONUTF8=1 and chcp 65001.",
        )
    )

    # Optional informational check for ffmpeg (non-fatal in probe_only mode)
    ffmpeg_bin = shutil.which("ffmpeg") or (
        str(find_binary("ffmpeg", settings.ffmpeg_path))
        if find_binary("ffmpeg", settings.ffmpeg_path)
        else None
    )
    if ffmpeg_bin:
        checks.append(DoctorCheck(name="ffmpeg_optional", ok=True, detail=str(ffmpeg_bin)))

    return checks
