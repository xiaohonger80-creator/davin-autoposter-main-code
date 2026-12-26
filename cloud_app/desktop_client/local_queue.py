"""Local SQLite queue tracking Scheduled & Work Processing jobs for the Desktop Client."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    group_id TEXT,
    platform TEXT NOT NULL,
    account_id TEXT NOT NULL,
    account_name TEXT NOT NULL,
    video_path TEXT NOT NULL,
    title TEXT NOT NULL,
    caption TEXT NOT NULL,
    status TEXT NOT NULL,
    scheduled_at TEXT,
    options_json TEXT NOT NULL DEFAULT '{}',
    platform_post_id TEXT,
    platform_url TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    at TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT,
    message TEXT NOT NULL
);
"""


def now_utc_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_utc_iso(raw: str | None) -> str | None:
    """Parse an ISO-8601 timestamp (with offset or Z) and normalize to UTC 'Z' string."""
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class LocalJobQueue:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            self._migrate(conn)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_schedule ON jobs(status, scheduled_at)"
            )
            conn.commit()

    def _migrate(self, conn: sqlite3.Connection) -> None:
        cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(jobs)").fetchall()
        }
        if "scheduled_at" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN scheduled_at TEXT")
        if "group_id" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN group_id TEXT")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def recover_interrupted(self) -> int:
        """Mark interrupted uploads from a prior crash so they are not silently double-posted."""
        now = now_utc_iso()
        with self._tx() as conn:
            rows = conn.execute("SELECT id FROM jobs WHERE status = 'uploading'").fetchall()
            for r in rows:
                jid = str(r["id"])
                msg = "App stopped while uploading; check platform before retrying."
                conn.execute(
                    "UPDATE jobs SET status = 'failed', last_error = ?, updated_at = ? "
                    "WHERE id = ?",
                    (msg, now, jid),
                )
                conn.execute(
                    "INSERT INTO job_events (job_id, at, from_status, to_status, message) "
                    "VALUES (?, ?, 'uploading', 'failed', ?)",
                    (jid, now, msg),
                )
            return len(rows)

    def create_job(
        self,
        *,
        platform: str,
        account_id: str,
        account_name: str,
        video_path: str,
        title: str,
        caption: str,
        options: dict[str, Any],
        scheduled_at: str | None = None,
        group_id: str | None = None,
    ) -> dict[str, Any]:
        jid = str(uuid4())
        now = now_utc_iso()
        sched_utc = normalize_utc_iso(scheduled_at)
        initial_status = "scheduled" if sched_utc else "queued"
        initial_msg = (
            f"Scheduled for {sched_utc} (auto-post when due)."
            if sched_utc
            else "Queued locally for direct upload from PC."
        )
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    id, group_id, platform, account_id, account_name, video_path,
                    title, caption, status, scheduled_at, options_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    jid,
                    group_id,
                    platform,
                    account_id,
                    account_name,
                    video_path,
                    title,
                    caption,
                    initial_status,
                    sched_utc,
                    json.dumps(options, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO job_events (job_id, at, from_status, to_status, message) "
                "VALUES (?, ?, NULL, ?, ?)",
                (jid, now, initial_status, initial_msg),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
            assert row is not None
            d = dict(row)
            d["options"] = json.loads(str(d.pop("options_json", "{}")))
            return d

    def claim_due_jobs(self, now_utc: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        """Atomically claim scheduled/queued jobs whose scheduled_at <= now_utc."""
        cutoff = normalize_utc_iso(now_utc) or now_utc_iso()
        claimed: list[dict[str, Any]] = []
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE status IN ('scheduled', 'queued')
                  AND (scheduled_at IS NULL OR scheduled_at <= ?)
                ORDER BY COALESCE(scheduled_at, created_at) ASC, id ASC
                LIMIT ?
                """,
                (cutoff, limit),
            ).fetchall()
            for r in rows:
                jid = str(r["id"])
                from_status = str(r["status"])
                conn.execute(
                    "UPDATE jobs SET status = 'uploading', last_error = NULL, updated_at = ? "
                    "WHERE id = ?",
                    (cutoff, jid),
                )
                msg = (
                    f"Schedule time reached ({r['scheduled_at']}) — starting upload."
                    if r["scheduled_at"]
                    else "Starting direct upload."
                )
                conn.execute(
                    "INSERT INTO job_events (job_id, at, from_status, to_status, message) "
                    "VALUES (?, ?, ?, 'uploading', ?)",
                    (jid, cutoff, from_status, msg),
                )
                d = dict(r)
                d["status"] = "uploading"
                d["options"] = json.loads(str(d.pop("options_json", "{}")))
                claimed.append(d)
        return claimed

    def transition(
        self,
        job_id: str,
        to_status: str,
        message: str,
        *,
        platform_post_id: str | None = None,
        platform_url: str | None = None,
        last_error: str | None = None,
    ) -> None:
        now = now_utc_iso()
        with self._tx() as conn:
            cur = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not cur:
                return
            from_status = str(cur["status"])
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, platform_post_id = COALESCE(?, platform_post_id),
                    platform_url = COALESCE(?, platform_url),
                    last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (to_status, platform_post_id, platform_url, last_error, now, job_id),
            )
            conn.execute(
                "INSERT INTO job_events (job_id, at, from_status, to_status, message) "
                "VALUES (?, ?, ?, ?, ?)",
                (job_id, now, from_status, to_status, message),
            )

    def reschedule_job(self, job_id: str, scheduled_at: str | None) -> dict[str, Any]:
        """Update a job's scheduled time, or pass None to trigger Post Now (queued)."""
        now = now_utc_iso()
        sched_utc = normalize_utc_iso(scheduled_at)
        new_status = "scheduled" if sched_utc else "queued"
        msg = (
            f"Rescheduled for {sched_utc}."
            if sched_utc
            else "Moved to immediate queue (Post Now)."
        )
        with self._tx() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                raise LookupError("Job not found.")
            old_status = str(row["status"])
            if old_status not in {"scheduled", "queued", "failed", "cancelled"}:
                raise ValueError(f"Cannot reschedule job in status '{old_status}'.")
            conn.execute(
                """
                UPDATE jobs SET status = ?, scheduled_at = ?, last_error = NULL, updated_at = ?
                WHERE id = ?
                """,
                (new_status, sched_utc, now, job_id),
            )
            conn.execute(
                "INSERT INTO job_events (job_id, at, from_status, to_status, message) "
                "VALUES (?, ?, ?, ?, ?)",
                (job_id, now, old_status, new_status, msg),
            )
            updated = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            assert updated is not None
            d = dict(updated)
            d["options"] = json.loads(str(d.pop("options_json", "{}")))
            return d

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        now = now_utc_iso()
        with self._tx() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                raise LookupError("Job not found.")
            old_status = str(row["status"])
            if old_status not in {"scheduled", "queued", "failed"}:
                raise ValueError(f"Cannot cancel job in status '{old_status}'.")
            conn.execute(
                "UPDATE jobs SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (now, job_id),
            )
            conn.execute(
                "INSERT INTO job_events (job_id, at, from_status, to_status, message) "
                "VALUES (?, ?, ?, 'cancelled', ?)",
                (job_id, now, old_status, "Cancelled by user."),
            )
            updated = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            assert updated is not None
            d = dict(updated)
            d["options"] = json.loads(str(d.pop("options_json", "{}")))
            return d

    def list_jobs(self, *, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? "
                    "ORDER BY COALESCE(scheduled_at, created_at) ASC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["options"] = json.loads(str(d.pop("options_json", "{}")))
                evs = conn.execute(
                    "SELECT at, from_status, to_status, message FROM job_events "
                    "WHERE job_id = ? ORDER BY id ASC",
                    (d["id"],),
                ).fetchall()
                d["events"] = [dict(e) for e in evs]
                out.append(d)
            return out
