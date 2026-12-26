"""Integration tests for service, SQLite WAL concurrency, backup, FakeUploader, and CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from autoposter.core.models import (
    JobStatus,
    PauseReason,
    Platform,
    PostSource,
    Privacy,
    UploadJob,
)
from autoposter.core.schedule import FakeClock, format_utc
from autoposter.core.service import (
    ValidationFailureError,
    add_post_from_sidecar,
    cancel_job,
    create_backup,
    initialize_database,
    run_doctor,
    show_post,
)
from autoposter.db import repo
from autoposter.db.connection import read_connection
from autoposter.paths import data_paths
from autoposter.uploaders.base import UploadContext
from autoposter.uploaders.fake import FakeUploader

FIXTURE_SIDECAR = Path(__file__).resolve().parent.parent / "fixtures" / "sidecar_khmer.json"


async def test_add_khmer_file_dedupe_duplicate_warning_and_dry_run(
    sample_khmer_media: tuple[Path, Path],
    make_settings: Any,
    tmp_path: Path,
) -> None:
    video, _thumb = sample_khmer_media
    settings = make_settings()

    # Write sidecar with UTF-8 BOM to verify BOM tolerance.
    meta = video.with_suffix(".json")
    raw_sidecar = json.loads(FIXTURE_SIDECAR.read_text(encoding="utf-8"))
    raw_sidecar["privacy"] = "public"  # Safe Mode must clamp this!
    meta.write_text(json.dumps(raw_sidecar, ensure_ascii=False), encoding="utf-8-sig")

    # 1. Dry run prints plans, creates zero DB files.
    dry = await add_post_from_sidecar(settings, video, meta, dry_run=True)
    assert dry.dry_run is True
    assert len(dry.plans) == 3
    by_platform = {p.platform: p for p in dry.plans}
    assert by_platform[Platform.YOUTUBE].requested_privacy == "public"
    assert by_platform[Platform.YOUTUBE].effective_privacy == "private"
    assert by_platform[Platform.FACEBOOK].effective_privacy == "DRAFT"
    assert by_platform[Platform.TIKTOK].effective_privacy == "inbox"
    assert not data_paths(settings.resolved_data_dir).db_path.exists()

    # 2. Real add preserves Khmer filename, folder, title, and hashtags unchanged.
    res1 = await add_post_from_sidecar(settings, video, meta, source=PostSource.CLI)
    assert res1.deduplicated is False
    assert res1.post_detail is not None
    post_id = res1.post_detail.post.id
    shown = show_post(settings, post_id)
    assert shown is not None
    assert shown.post.video_path == str(video)
    assert "រឿង ភាគ ១ 🌾.mp4" in shown.post.video_path
    assert "រឿង និទាន ខ្មែរ" in shown.post.video_path
    assert shown.post.title == "រឿងនិទានខ្មែរ ភាគ ១ 🌾"

    # 3. Adding identical sidecar twice returns the same single post.
    res2 = await add_post_from_sidecar(settings, video, meta, source=PostSource.CLI)
    assert res2.deduplicated is True
    assert res2.post_detail is not None
    assert res2.post_detail.post.id == post_id

    # 4. Same video hash with a different idempotency_key pauses with duplicate_warning.
    meta2 = tmp_path / "alt.json"
    alt_sidecar = dict(raw_sidecar)
    alt_sidecar["idempotency_key"] = "custom-key-0001"
    alt_sidecar["thumbnail"] = None
    meta2.write_text(json.dumps(alt_sidecar, ensure_ascii=False), encoding="utf-8")
    res3 = await add_post_from_sidecar(settings, video, meta2, source=PostSource.CLI)
    assert res3.deduplicated is False
    assert res3.duplicate_video_warning is True
    assert res3.post_detail is not None
    assert all(
        t.status == JobStatus.PAUSED_USER_ACTION
        and t.pause_reason == PauseReason.DUPLICATE_WARNING.value
        for t in res3.post_detail.targets
    )

    # 5. Cancel moves waiting targets to skipped.
    skipped, untouched = cancel_job(settings, post_id)
    assert len(skipped) == 3
    assert len(untouched) == 0


async def test_add_rejects_naive_datetime_and_overlong_title(
    sample_khmer_media: tuple[Path, Path],
    make_settings: Any,
    tmp_path: Path,
) -> None:
    video, _ = sample_khmer_media
    settings = make_settings()

    bad_time = tmp_path / "naive.json"
    payload = json.loads(FIXTURE_SIDECAR.read_text(encoding="utf-8"))
    payload["scheduled_at"] = "2027-01-05T19:00:00"
    payload["thumbnail"] = None
    bad_time.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValidationFailureError, match="timezone offset"):
        await add_post_from_sidecar(settings, video, bad_time)

    bad_title = tmp_path / "long_title.json"
    payload2 = json.loads(FIXTURE_SIDECAR.read_text(encoding="utf-8"))
    payload2["title"] = "ក" * 101
    payload2["thumbnail"] = None
    bad_title.write_text(json.dumps(payload2, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValidationFailureError, match="100 characters"):
        await add_post_from_sidecar(settings, video, bad_title)


async def test_claim_enforces_one_active_per_platform_and_backup_online_api(
    sample_khmer_media: tuple[Path, Path],
    make_settings: Any,
    tmp_path: Path,
) -> None:
    video, _ = sample_khmer_media
    settings = make_settings()
    clock = FakeClock(datetime(2026, 12, 26, 1, 0, 0, tzinfo=UTC))
    db_path, created = initialize_database(settings, clock=clock)
    assert created is True

    # Insert two YouTube posts due now.
    for idx in (1, 2):
        meta = tmp_path / f"m{idx}.json"
        meta.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "idempotency_key": f"claim-test-{idx:04d}",
                    "title": f"Post {idx}",
                    "targets": {"youtube": {"made_for_kids": False}},
                }
            ),
            encoding="utf-8",
        )
        await add_post_from_sidecar(settings, video, meta, clock=clock)

    now_utc = format_utc(clock.now())
    lease_until = format_utc(clock.now() + timedelta(minutes=5))
    first = repo.claim_next_target(
        db_path, worker_id="w1", now_utc=now_utc, lease_until_utc=lease_until
    )
    assert first is not None
    # Note: second post was paused with duplicate_warning; queue it manually to test claim lock.
    posts = repo.list_posts(db_path)
    second_target = next(t for p in posts for t in p.targets if t.id != first.id)
    repo.transition_target_status(
        db_path, second_target.id, JobStatus.QUEUED, now_utc=now_utc, message="User confirmed"
    )
    # Platform already has one active ('validating') target, so claiming again returns None!
    assert (
        repo.claim_next_target(
            db_path, worker_id="w2", now_utc=now_utc, lease_until_utc=lease_until
        )
        is None
    )

    backup_file = create_backup(settings, tmp_path / "backups" / "snap.db", clock=clock)
    assert backup_file.is_file()
    with read_connection(backup_file) as conn:
        count = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
    assert count == 2


def test_two_processes_writing_concurrently(make_settings: Any) -> None:
    settings = make_settings()
    db_path, _ = initialize_database(settings)

    worker_code = """
import sys
from pathlib import Path
from uuid import uuid4
from autoposter.db import repo

db = Path(sys.argv[1])
prefix = sys.argv[2]
for i in range(15):
    repo.create_post_with_targets(
        db,
        post_id=f"{prefix}-{i}-{uuid4().hex}",
        idempotency_key=f"mp-{prefix}-{i:03d}",
        source=repo.PostSource.CLI,
        video_path="រឿង.mp4",
        video_sha256=f"{i:064d}",
        video_size=1024,
        thumbnail_path=None,
        title=f"Proc {prefix} #{i}",
        description="",
        hashtags=[],
        privacy=repo.Privacy.PRIVATE,
        ai_generated=False,
        probe=None,
        scheduled_at=None,
        targets_spec=[{
            "id": str(uuid4()),
            "platform": "youtube",
            "status": "queued",
            "effective_privacy": "private",
            "event_message": "concurrent insert",
        }],
        now_utc="2026-12-26T00:00:00Z",
    )
"""
    p1 = subprocess.Popen([sys.executable, "-c", worker_code, str(db_path), "A"])
    p2 = subprocess.Popen([sys.executable, "-c", worker_code, str(db_path), "B"])
    assert p1.wait(timeout=30) == 0
    assert p2.wait(timeout=30) == 0

    with read_connection(db_path) as conn:
        total = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
    assert total == 30


class _RecordingCtx(UploadContext):
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def save_session(
        self,
        *,
        session_uri: str | None = None,
        session_ref: str | None = None,
        session_expires_at: str | None = None,
    ) -> None:
        self.calls.append("save_session")

    async def save_progress(self, bytes_sent: int) -> None:
        self.calls.append(f"save_progress:{bytes_sent}")

    async def mark_commit_sent(self) -> None:
        self.calls.append("mark_commit_sent")

    async def mark_confirmed(self) -> None:
        self.calls.append("mark_confirmed")


async def test_fake_uploader_contract_and_safe_mode_guard(tmp_path: Path) -> None:
    uploader = FakeUploader(Platform.YOUTUBE)
    ctx = _RecordingCtx()
    job = UploadJob(
        target_id="t1",
        post_id="p1",
        platform=Platform.YOUTUBE,
        account_id=1,
        account_external_id="default",
        account_display_name="default youtube",
        video_path=tmp_path / "v.mp4",
        video_size=1024,
        title="t",
        description="",
        requested_privacy=Privacy.PRIVATE,
        effective_privacy="private",
        ai_generated=False,
        safe_mode=True,
    )
    await uploader.preflight(job)
    outcome = await uploader.upload(job, ctx)
    assert outcome.platform_post_id == "fake-post-t1"
    assert ctx.calls == ["save_session", "save_progress:1024", "mark_commit_sent", "mark_confirmed"]

    unsafe = job.model_copy(update={"effective_privacy": "public", "safe_mode": True})
    with pytest.raises(PermissionError):
        await uploader.upload(unsafe, ctx)


def test_doctor_and_cli_khmer_roundtrip(
    sample_khmer_media: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    video, _ = sample_khmer_media
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["DATA_DIR"] = str(tmp_path / "cli_data")
    env["INBOX_DIR"] = str(tmp_path / "cli_inbox")

    meta = video.with_suffix(".json")
    meta.write_text(FIXTURE_SIDECAR.read_text(encoding="utf-8"), encoding="utf-8")

    gen = subprocess.run(
        [sys.executable, "-m", "autoposter", "gen-key"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    assert len(gen.stdout.strip()) >= 32

    add_dry = subprocess.run(
        [sys.executable, "-m", "autoposter", "add", str(video), "--meta", str(meta), "--dry-run"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    assert "DRY RUN" in add_dry.stdout
    assert "effective_privacy" in add_dry.stdout.lower() or "Effective privacy:" in add_dry.stdout

    add_real = subprocess.run(
        [sys.executable, "-m", "autoposter", "add", str(video), "--meta", str(meta)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    assert "រឿង ភាគ ១ 🌾.mp4" in add_real.stdout
    assert "រឿងនិទានខ្មែរ ភាគ ១ 🌾" in add_real.stdout

    listed = subprocess.run(
        [sys.executable, "-m", "autoposter", "list"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    assert "SAFE MODE" in listed.stdout
    assert "រឿងនិទានខ្មែរ ភាគ ១ 🌾" in listed.stdout

    checks = run_doctor(make_settings_inline(tmp_path))
    names = {c.name for c in checks}
    assert {
        "python",
        "ffprobe",
        "data_dir_local",
        "disk_space",
        "hardware_profile",
        "keyring",
        "timezone",
        "utf8_output",
    }.issubset(names)


def make_settings_inline(tmp_path: Path) -> Any:
    from autoposter.config import Settings

    return Settings(
        _env_file=None,
        data_dir=tmp_path / "doc_data",
        inbox_dir=tmp_path / "doc_inbox",
    )
