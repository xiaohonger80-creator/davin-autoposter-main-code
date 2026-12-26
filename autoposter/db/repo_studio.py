"""SQLite storage helpers for Studio Pro features (auto-migrated side tables).

Keeps schema_version = 1 untouched while adding optional creator-studio tables safely
via CREATE TABLE IF NOT EXISTS on startup.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from autoposter.db.connection import read_connection, write_transaction

_STUDIO_DDL = """
CREATE TABLE IF NOT EXISTS page_templates (
  account_id         INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
  cta_text           TEXT NOT NULL DEFAULT '',
  hashtags_json      TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(hashtags_json)),
  first_comment_tpl  TEXT NOT NULL DEFAULT '',
  outro_path         TEXT NOT NULL DEFAULT '',
  watermark_path     TEXT NOT NULL DEFAULT '',
  watermark_corner   TEXT NOT NULL DEFAULT 'bottom_right',
  updated_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS page_groups (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  name             TEXT NOT NULL UNIQUE,
  account_ids_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(account_ids_json)),
  created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS posting_slots (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  label      TEXT NOT NULL DEFAULT '',
  time_hhmm  TEXT NOT NULL,
  days_csv   TEXT NOT NULL DEFAULT '0,1,2,3,4,5,6',
  enabled    INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1))
);

CREATE TABLE IF NOT EXISTS comment_templates (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT NOT NULL UNIQUE,
  body       TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delayed_comments (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  target_id        TEXT,
  account_id       INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  platform_post_id TEXT NOT NULL,
  comment_text     TEXT NOT NULL,
  run_at           TEXT NOT NULL,
  status           TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending','sent','failed','cancelled')),
  last_error       TEXT,
  created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_delayed_comments_due ON delayed_comments(status, run_at);

CREATE TABLE IF NOT EXISTS analytics_snapshots (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id   INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  target_id    TEXT,
  platform     TEXT NOT NULL,
  followers    INTEGER NOT NULL DEFAULT 0,
  views        INTEGER NOT NULL DEFAULT 0,
  likes        INTEGER NOT NULL DEFAULT 0,
  comments     INTEGER NOT NULL DEFAULT 0,
  shares       INTEGER NOT NULL DEFAULT 0,
  captured_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_snapshots_acc_time ON analytics_snapshots(account_id, captured_at);

CREATE TABLE IF NOT EXISTS upload_speed_samples (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  bytes_sent   INTEGER NOT NULL,
  duration_sec REAL NOT NULL,
  recorded_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_health (
  account_id   INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
  status       TEXT NOT NULL,
  detail       TEXT NOT NULL DEFAULT '',
  can_publish  INTEGER NOT NULL DEFAULT 0 CHECK (can_publish IN (0,1)),
  checked_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS archived_posts (
  post_id      TEXT PRIMARY KEY REFERENCES posts(id) ON DELETE CASCADE,
  archived_at  TEXT NOT NULL
);
"""

RUNTIME_DEFAULTS: dict[str, Any] = {
    "queue_paused": False,
    "upload_limit_mbps": 0.0,
    "night_mode_enabled": False,
    "night_start_hhmm": "23:00",
    "night_end_hhmm": "06:00",
    "stagger_minutes": 0,
    "posted_retention_days": 30,
    "hide_placeholders": True,
    "confirm_public_post": True,
    "auto_daily_backup": True,
    "notify_on_publish": True,
    "notify_on_fail": True,
    "auto_cleanup_posted": False,
}


def ensure_studio_tables(db_path: Path) -> None:
    """Create Studio Pro side tables if missing (idempotent, preserves schema_version)."""
    if not db_path.is_file():
        return
    with write_transaction(db_path) as conn:
        for stmt in _STUDIO_DDL.split(";"):
            cleaned = stmt.strip()
            if cleaned:
                conn.execute(cleaned)


def _row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


# --- Runtime Studio Settings ---


def get_runtime_settings(db_path: Path) -> dict[str, Any]:
    ensure_studio_tables(db_path)
    out = dict(RUNTIME_DEFAULTS)
    with read_connection(db_path) as conn:
        rows = conn.execute("SELECT key, value_json FROM app_settings").fetchall()
        for r in rows:
            key = str(r["key"])
            if key in RUNTIME_DEFAULTS:
                out[key] = json.loads(str(r["value_json"]))
    return out


def update_runtime_settings(db_path: Path, updates: dict[str, Any], now_utc: str) -> dict[str, Any]:
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        for key, val in updates.items():
            if key not in RUNTIME_DEFAULTS:
                continue
            conn.execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                  value_json = excluded.value_json,
                  updated_at = excluded.updated_at
                """,
                (key, json.dumps(val, ensure_ascii=False), now_utc),
            )
    return get_runtime_settings(db_path)


def get_ai_config(db_path: Path, *, include_secret: bool = False) -> dict[str, Any]:
    ensure_studio_tables(db_path)
    with read_connection(db_path) as conn:
        row = conn.execute(
            "SELECT value_json FROM app_settings WHERE key = 'ai_config'"
        ).fetchone()
    raw = json.loads(str(row["value_json"])) if row is not None else {}
    cfg = {
        "provider": str(raw.get("provider") or "offline"),
        "model": str(raw.get("model") or ""),
        "endpoint": str(raw.get("endpoint") or ""),
        "has_api_key": bool(raw.get("api_key")),
    }
    if include_secret:
        cfg["api_key"] = str(raw.get("api_key") or "")
    return cfg


def save_ai_config(db_path: Path, payload: dict[str, Any], now_utc: str) -> dict[str, Any]:
    existing = get_ai_config(db_path, include_secret=True)
    new_key = payload.get("api_key")
    api_key = existing["api_key"] if new_key is None else str(new_key).strip()
    saved = {
        "provider": str(payload.get("provider") or existing["provider"] or "offline"),
        "model": str(
            payload.get("model") if payload.get("model") is not None else existing["model"]
        ),
        "endpoint": str(
            payload.get("endpoint") if payload.get("endpoint") is not None else existing["endpoint"]
        ),
        "api_key": api_key,
    }
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO app_settings (key, value_json, updated_at)
            VALUES ('ai_config', ?, ?)
            ON CONFLICT(key) DO UPDATE SET
              value_json = excluded.value_json,
              updated_at = excluded.updated_at
            """,
            (json.dumps(saved, ensure_ascii=False), now_utc),
        )
    return get_ai_config(db_path, include_secret=False)


def get_telegram_config(db_path: Path, *, include_secret: bool = False) -> dict[str, Any]:
    ensure_studio_tables(db_path)
    with read_connection(db_path) as conn:
        row = conn.execute(
            "SELECT value_json FROM app_settings WHERE key = 'telegram_config'"
        ).fetchone()
    raw = json.loads(str(row["value_json"])) if row is not None else {}
    out: dict[str, Any] = {
        "has_bot_token": bool(raw.get("bot_token")),
        "chat_id": str(raw.get("chat_id") or ""),
    }
    if include_secret:
        out["bot_token"] = str(raw.get("bot_token") or "")
    return out


def save_telegram_config(
    db_path: Path, *, bot_token: str | None, chat_id: str | None, now_utc: str
) -> dict[str, Any]:
    existing = get_telegram_config(db_path, include_secret=True)
    saved = {
        "bot_token": existing["bot_token"] if bot_token is None else bot_token.strip(),
        "chat_id": existing["chat_id"] if chat_id is None else chat_id.strip(),
    }
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO app_settings (key, value_json, updated_at)
            VALUES ('telegram_config', ?, ?)
            ON CONFLICT(key) DO UPDATE SET
              value_json = excluded.value_json,
              updated_at = excluded.updated_at
            """,
            (json.dumps(saved, ensure_ascii=False), now_utc),
        )
    return get_telegram_config(db_path, include_secret=False)


# --- Page Templates (CTA, Hashtags, First Comment, Watermark, Outro) ---


def list_page_templates(db_path: Path) -> list[dict[str, Any]]:
    ensure_studio_tables(db_path)
    with read_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT t.*, a.display_name, a.external_id, a.platform
            FROM page_templates t
            JOIN accounts a ON a.id = t.account_id
            ORDER BY a.platform, a.display_name
            """
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = _row_dict(r)
        d["hashtags"] = json.loads(str(d.pop("hashtags_json", "[]")))
        out.append(d)
    return out


def upsert_page_template(
    db_path: Path,
    *,
    account_id: int,
    cta_text: str,
    hashtags: list[str],
    first_comment_tpl: str,
    outro_path: str,
    watermark_path: str,
    watermark_corner: str,
    now_utc: str,
) -> dict[str, Any]:
    ensure_studio_tables(db_path)
    clean_tags = [h.lstrip("#").strip() for h in hashtags if h.strip()]
    corner = watermark_corner if watermark_corner in {
        "top_left",
        "top_right",
        "bottom_left",
        "bottom_right",
    } else "bottom_right"
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO page_templates (
              account_id, cta_text, hashtags_json, first_comment_tpl,
              outro_path, watermark_path, watermark_corner, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
              cta_text = excluded.cta_text,
              hashtags_json = excluded.hashtags_json,
              first_comment_tpl = excluded.first_comment_tpl,
              outro_path = excluded.outro_path,
              watermark_path = excluded.watermark_path,
              watermark_corner = excluded.watermark_corner,
              updated_at = excluded.updated_at
            """,
            (
                account_id,
                cta_text,
                json.dumps(clean_tags, ensure_ascii=False),
                first_comment_tpl,
                outro_path,
                watermark_path,
                corner,
                now_utc,
            ),
        )
        row = conn.execute(
            "SELECT * FROM page_templates WHERE account_id = ?", (account_id,)
        ).fetchone()
    assert row is not None
    d = _row_dict(row)
    d["hashtags"] = json.loads(str(d.pop("hashtags_json", "[]")))
    return d


def delete_page_template(db_path: Path, account_id: int) -> bool:
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        cur = conn.execute("DELETE FROM page_templates WHERE account_id = ?", (account_id,))
        return cur.rowcount > 0


# --- Page Groups / Bundles ---


def list_page_groups(db_path: Path) -> list[dict[str, Any]]:
    ensure_studio_tables(db_path)
    with read_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM page_groups ORDER BY name ASC").fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = _row_dict(r)
        d["account_ids"] = json.loads(str(d.pop("account_ids_json", "[]")))
        out.append(d)
    return out


def upsert_page_group(
    db_path: Path, *, name: str, account_ids: list[int], now_utc: str
) -> dict[str, Any]:
    ensure_studio_tables(db_path)
    clean_ids = sorted({int(i) for i in account_ids})
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO page_groups (name, account_ids_json, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET account_ids_json = excluded.account_ids_json
            """,
            (name.strip(), json.dumps(clean_ids), now_utc),
        )
        row = conn.execute(
            "SELECT * FROM page_groups WHERE name = ?", (name.strip(),)
        ).fetchone()
    assert row is not None
    d = _row_dict(row)
    d["account_ids"] = json.loads(str(d.pop("account_ids_json", "[]")))
    return d


def delete_page_group(db_path: Path, group_id: int) -> bool:
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        cur = conn.execute("DELETE FROM page_groups WHERE id = ?", (group_id,))
        return cur.rowcount > 0


# --- Posting Slots ---


def list_posting_slots(db_path: Path) -> list[dict[str, Any]]:
    ensure_studio_tables(db_path)
    with read_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM posting_slots ORDER BY time_hhmm ASC, id ASC").fetchall()
    return [_row_dict(r) for r in rows]


def add_posting_slot(
    db_path: Path, *, label: str, time_hhmm: str, days_csv: str, enabled: bool = True
) -> dict[str, Any]:
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO posting_slots (label, time_hhmm, days_csv, enabled)
            VALUES (?, ?, ?, ?)
            """,
            (label.strip(), time_hhmm.strip(), days_csv.strip(), 1 if enabled else 0),
        )
        row = conn.execute("SELECT * FROM posting_slots WHERE id = ?", (cur.lastrowid,)).fetchone()
    assert row is not None
    return _row_dict(row)


def delete_posting_slot(db_path: Path, slot_id: int) -> bool:
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        cur = conn.execute("DELETE FROM posting_slots WHERE id = ?", (slot_id,))
        return cur.rowcount > 0


# --- Comment Templates & Delayed Comments ---


def list_comment_templates(db_path: Path) -> list[dict[str, Any]]:
    ensure_studio_tables(db_path)
    with read_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM comment_templates ORDER BY name ASC").fetchall()
    return [_row_dict(r) for r in rows]


def upsert_comment_template(
    db_path: Path, *, name: str, body: str, now_utc: str
) -> dict[str, Any]:
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO comment_templates (name, body, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET body = excluded.body
            """,
            (name.strip(), body.strip(), now_utc),
        )
        row = conn.execute(
            "SELECT * FROM comment_templates WHERE name = ?", (name.strip(),)
        ).fetchone()
    assert row is not None
    return _row_dict(row)


def delete_comment_template(db_path: Path, tpl_id: int) -> bool:
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        cur = conn.execute("DELETE FROM comment_templates WHERE id = ?", (tpl_id,))
        return cur.rowcount > 0


def list_delayed_comments(db_path: Path, *, limit: int = 100) -> list[dict[str, Any]]:
    ensure_studio_tables(db_path)
    with read_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT dc.*, a.display_name, a.platform
            FROM delayed_comments dc
            JOIN accounts a ON a.id = dc.account_id
            ORDER BY dc.status = 'pending' DESC, dc.run_at ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [_row_dict(r) for r in rows]


def schedule_delayed_comment(
    db_path: Path,
    *,
    target_id: str | None,
    account_id: int,
    platform_post_id: str,
    comment_text: str,
    run_at: str,
    now_utc: str,
) -> dict[str, Any]:
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO delayed_comments (
              target_id, account_id, platform_post_id, comment_text, run_at, status, created_at
            ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
            """,
            (target_id, account_id, platform_post_id, comment_text.strip(), run_at, now_utc),
        )
        row = conn.execute(
            "SELECT * FROM delayed_comments WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
    assert row is not None
    return _row_dict(row)


def claim_due_delayed_comments(db_path: Path, now_utc: str) -> list[dict[str, Any]]:
    ensure_studio_tables(db_path)
    with read_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT dc.*, a.external_id, a.platform
            FROM delayed_comments dc
            JOIN accounts a ON a.id = dc.account_id
            WHERE dc.status = 'pending' AND dc.run_at <= ?
            ORDER BY dc.run_at ASC
            LIMIT 10
            """,
            (now_utc,),
        ).fetchall()
    return [_row_dict(r) for r in rows]


def mark_delayed_comment(
    db_path: Path, comment_id: int, *, status: str, last_error: str | None = None
) -> None:
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        conn.execute(
            "UPDATE delayed_comments SET status = ?, last_error = ? WHERE id = ?",
            (status, last_error, comment_id),
        )


def delete_delayed_comment(db_path: Path, comment_id: int) -> bool:
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        cur = conn.execute("DELETE FROM delayed_comments WHERE id = ?", (comment_id,))
        return cur.rowcount > 0


# --- Analytics Snapshots & Upload Speed ---


def save_analytics_snapshot(
    db_path: Path,
    *,
    account_id: int,
    platform: str,
    followers: int,
    views: int,
    likes: int,
    comments: int = 0,
    shares: int = 0,
    target_id: str | None = None,
    captured_at: str,
) -> None:
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO analytics_snapshots (
              account_id, target_id, platform, followers, views, likes, comments, shares,
              captured_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                target_id,
                platform,
                followers,
                views,
                likes,
                comments,
                shares,
                captured_at,
            ),
        )


def list_analytics_snapshots(db_path: Path, *, limit: int = 200) -> list[dict[str, Any]]:
    ensure_studio_tables(db_path)
    with read_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT s.*, a.display_name
            FROM analytics_snapshots s
            JOIN accounts a ON a.id = s.account_id
            ORDER BY s.captured_at DESC, s.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [_row_dict(r) for r in rows]


def record_upload_speed(
    db_path: Path, *, bytes_sent: int, duration_sec: float, recorded_at: str
) -> None:
    if bytes_sent <= 0 or duration_sec <= 0.05:
        return
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO upload_speed_samples (bytes_sent, duration_sec, recorded_at)
            VALUES (?, ?, ?)
            """,
            (bytes_sent, round(duration_sec, 3), recorded_at),
        )
        conn.execute(
            """
            DELETE FROM upload_speed_samples
            WHERE id NOT IN (SELECT id FROM upload_speed_samples ORDER BY id DESC LIMIT 100)
            """
        )


def get_avg_upload_speed_mbps(db_path: Path) -> float:
    """Return average upload speed in MiB/s across recent samples (0.0 if no samples)."""
    ensure_studio_tables(db_path)
    with read_connection(db_path) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(bytes_sent), 0), COALESCE(SUM(duration_sec), 0.0) "
            "FROM upload_speed_samples"
        ).fetchone()
    if row is None or float(row[1]) <= 0:
        return 0.0
    return round((float(row[0]) / (1024 * 1024)) / float(row[1]), 2)


# --- Account Health ---


def save_account_health(
    db_path: Path,
    *,
    account_id: int,
    status: str,
    detail: str,
    can_publish: bool,
    checked_at: str,
) -> None:
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO account_health (account_id, status, detail, can_publish, checked_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
              status = excluded.status,
              detail = excluded.detail,
              can_publish = excluded.can_publish,
              checked_at = excluded.checked_at
            """,
            (account_id, status, detail, 1 if can_publish else 0, checked_at),
        )


def list_account_health(db_path: Path) -> list[dict[str, Any]]:
    ensure_studio_tables(db_path)
    with read_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT a.id AS account_id, a.platform, a.external_id, a.display_name,
                   a.status AS account_status,
                   h.status AS health_status, h.detail, h.can_publish, h.checked_at
            FROM accounts a
            LEFT JOIN account_health h ON h.account_id = a.id
            ORDER BY a.platform, a.display_name
            """
        ).fetchall()
    return [_row_dict(r) for r in rows]


# --- Archive Published / Old Posts ---


def list_archived_post_ids(db_path: Path) -> set[str]:
    ensure_studio_tables(db_path)
    with read_connection(db_path) as conn:
        rows = conn.execute("SELECT post_id FROM archived_posts").fetchall()
    return {str(r["post_id"]) for r in rows}


def set_post_archived(db_path: Path, post_id: str, *, archived: bool, now_utc: str) -> None:
    ensure_studio_tables(db_path)
    with write_transaction(db_path) as conn:
        if archived:
            conn.execute(
                """
                INSERT INTO archived_posts (post_id, archived_at) VALUES (?, ?)
                ON CONFLICT(post_id) DO UPDATE SET archived_at = excluded.archived_at
                """,
                (post_id, now_utc),
            )
        else:
            conn.execute("DELETE FROM archived_posts WHERE post_id = ?", (post_id,))


def cleanup_placeholder_accounts(db_path: Path) -> dict[str, int]:
    """Remove unused disconnected Phase-0 placeholder accounts safely.

    Skips any account still referenced by post_targets (RESTRICT FK).
    """
    removed = 0
    skipped = 0
    with write_transaction(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id FROM accounts
            WHERE status = 'reauth_required'
              AND (external_id = 'default' OR display_name LIKE '%(not connected)%')
            """
        ).fetchall()
        for r in rows:
            aid = int(r["id"])
            ref = conn.execute(
                "SELECT 1 FROM post_targets WHERE account_id = ? LIMIT 1", (aid,)
            ).fetchone()
            if ref is not None:
                skipped += 1
                continue
            conn.execute("DELETE FROM accounts WHERE id = ?", (aid,))
            removed += 1
    return {"removed": removed, "skipped_referenced": skipped}
