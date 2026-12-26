"""Multi-user SQLite WAL database layer for the HTTPS Auth Relay Server."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'admin')) DEFAULT 'user',
    is_active INTEGER NOT NULL DEFAULT 1,
    daily_quota INTEGER NOT NULL DEFAULT 30,
    quota_used_today INTEGER NOT NULL DEFAULT 0,
    quota_day TEXT NOT NULL DEFAULT '',
    google_sub TEXT UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    client_type TEXT NOT NULL CHECK (client_type IN ('web', 'desktop')),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS oauth_states (
    state TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    platform TEXT NOT NULL CHECK (platform IN ('youtube', 'facebook', 'tiktok')),
    mode TEXT NOT NULL CHECK (mode IN ('web', 'desktop')),
    pkce_verifier TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS connected_accounts (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    platform TEXT NOT NULL CHECK (platform IN ('youtube', 'facebook', 'tiktok')),
    external_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    avatar_url TEXT,
    scopes TEXT NOT NULL DEFAULT '',
    access_token_enc TEXT NOT NULL,
    refresh_token_enc TEXT,
    access_expires_at TEXT,
    status TEXT NOT NULL DEFAULT 'connected'
        CHECK (status IN ('connected', 'reauth_required', 'revoked')),
    updated_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(user_id, platform, external_id)
);
CREATE INDEX IF NOT EXISTS idx_conn_user ON connected_accounts(user_id, platform);

CREATE TABLE IF NOT EXISTS facebook_pages (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    fb_account_id TEXT NOT NULL REFERENCES connected_accounts(id) ON DELETE CASCADE,
    page_id TEXT NOT NULL,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    tasks_json TEXT NOT NULL DEFAULT '[]',
    page_token_enc TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    UNIQUE(user_id, page_id)
);
CREATE INDEX IF NOT EXISTS idx_fb_pages_user ON facebook_pages(user_id, is_active);

CREATE TABLE IF NOT EXISTS onboarding_tracker (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL,
    platform TEXT NOT NULL CHECK (platform IN ('youtube', 'facebook', 'tiktok')),
    platform_handle TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'added_in_portal', 'connected', 'rejected')),
    note TEXT NOT NULL DEFAULT '',
    updated_by TEXT,
    updated_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_user_id TEXT,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at DESC);

CREATE TABLE IF NOT EXISTS deletion_requests (
    confirmation_code TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    external_user_id TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS activity_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT,
    client_ip TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL CHECK (category IN ('ui_click', 'job', 'file_integrity', 'security')),
    event_name TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_activity_created ON activity_events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_activity_cat ON activity_events(category, id DESC);
"""


def utc_now() -> datetime:
    return datetime.now(UTC)


def fmt_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_day(dt: datetime | None = None) -> str:
    return (dt or utc_now()).astimezone(UTC).strftime("%Y-%m-%d")


class AuthDatabase:
    """Thread-safe SQLite WAL repository for the Auth Relay Server."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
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

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    # --- Users ---

    def count_users(self) -> int:
        with self.read() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()
            return int(row["c"]) if row else 0

    def create_user(
        self,
        *,
        email: str,
        display_name: str,
        password_hash: str,
        role: str,
        daily_quota: int,
        google_sub: str | None = None,
    ) -> dict[str, Any]:
        uid = str(uuid4())
        now = fmt_utc(utc_now())
        clean_email = email.strip().lower()
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO users (
                    id, email, display_name, password_hash, role,
                    is_active, daily_quota, quota_used_today, quota_day,
                    google_sub, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, 0, ?, ?, ?, ?)
                """,
                (uid, clean_email, display_name.strip(), password_hash, role,
                 daily_quota, utc_day(), google_sub, now, now),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            assert row is not None
            return dict(row)

    def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE email = ?", (email.strip().lower(),)
            ).fetchone()
            return dict(row) if row else None

    def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return dict(row) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                """
                SELECT u.id, u.email, u.display_name, u.role, u.is_active,
                       u.daily_quota, u.quota_used_today, u.quota_day,
                       u.created_at, u.updated_at,
                       (SELECT COUNT(*) FROM connected_accounts c WHERE c.user_id = u.id
                        AND c.status = 'connected') AS connected_count,
                       (SELECT COUNT(*) FROM facebook_pages p WHERE p.user_id = u.id
                        AND p.is_active = 1) AS fb_page_count
                FROM users u
                ORDER BY u.created_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def update_user_admin(
        self,
        user_id: str,
        *,
        is_active: bool | None = None,
        daily_quota: int | None = None,
        role: str | None = None,
    ) -> dict[str, Any] | None:
        now = fmt_utc(utc_now())
        with self.tx() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                return None
            new_active = int(is_active) if is_active is not None else int(row["is_active"])
            new_quota = daily_quota if daily_quota is not None else int(row["daily_quota"])
            new_role = role if role is not None else str(row["role"])
            conn.execute(
                """
                UPDATE users SET is_active = ?, daily_quota = ?, role = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_active, new_quota, new_role, now, user_id),
            )
            if not new_active:
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return dict(updated) if updated else None

    def consume_daily_quota(self, user_id: str) -> tuple[bool, int, int]:
        """Atomically consume 1 upload token release; returns (allowed, used, limit)."""
        today = utc_day()
        with self.tx() as conn:
            row = conn.execute(
                "SELECT daily_quota, quota_used_today, quota_day FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if not row:
                return False, 0, 0
            limit = int(row["daily_quota"])
            used = int(row["quota_used_today"]) if str(row["quota_day"]) == today else 0
            if used >= limit:
                return False, used, limit
            new_used = used + 1
            conn.execute(
                "UPDATE users SET quota_used_today = ?, quota_day = ?, updated_at = ? WHERE id = ?",
                (new_used, today, fmt_utc(utc_now()), user_id),
            )
            return True, new_used, limit

    def delete_user(self, user_id: str) -> bool:
        with self.tx() as conn:
            cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            return cur.rowcount > 0

    # --- Sessions ---

    def create_session(
        self, *, token_hash: str, user_id: str, client_type: str, ttl_hours: int
    ) -> str:
        now = utc_now()
        exp = fmt_utc(now + timedelta(hours=ttl_hours))
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO sessions (token_hash, user_id, client_type, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (token_hash, user_id, client_type, exp, fmt_utc(now)),
            )
        return exp

    def get_session_user(self, token_hash: str) -> dict[str, Any] | None:
        now = fmt_utc(utc_now())
        with self.read() as conn:
            row = conn.execute(
                """
                SELECT u.*, s.client_type, s.expires_at AS session_expires_at
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = ? AND s.expires_at > ? AND u.is_active = 1
                """,
                (token_hash, now),
            ).fetchone()
            return dict(row) if row else None

    def delete_session(self, token_hash: str) -> None:
        with self.tx() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    # --- OAuth states ---

    def save_oauth_state(
        self,
        *,
        state: str,
        user_id: str,
        platform: str,
        mode: str,
        pkce_verifier: str,
        redirect_uri: str,
        ttl_minutes: int,
    ) -> None:
        now = utc_now()
        with self.tx() as conn:
            conn.execute(
                "DELETE FROM oauth_states WHERE expires_at <= ?", (fmt_utc(now),)
            )
            conn.execute(
                """
                INSERT INTO oauth_states (
                    state, user_id, platform, mode, pkce_verifier,
                    redirect_uri, expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    state,
                    user_id,
                    platform,
                    mode,
                    pkce_verifier,
                    redirect_uri,
                    fmt_utc(now + timedelta(minutes=ttl_minutes)),
                    fmt_utc(now),
                ),
            )

    def consume_oauth_state(self, state: str, platform: str) -> dict[str, Any] | None:
        now = fmt_utc(utc_now())
        with self.tx() as conn:
            row = conn.execute(
                """
                SELECT * FROM oauth_states
                WHERE state = ? AND platform = ? AND expires_at > ?
                """,
                (state, platform, now),
            ).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM oauth_states WHERE state = ?", (state,))
            return dict(row)

    # --- Connected accounts ---

    def upsert_connected_account(
        self,
        *,
        user_id: str,
        platform: str,
        external_id: str,
        display_name: str,
        avatar_url: str | None,
        scopes: str,
        access_token_enc: str,
        refresh_token_enc: str | None,
        access_expires_at: str | None,
        status: str = "connected",
    ) -> dict[str, Any]:
        now = fmt_utc(utc_now())
        with self.tx() as conn:
            existing = conn.execute(
                """
                SELECT id, refresh_token_enc FROM connected_accounts
                WHERE user_id = ? AND platform = ? AND external_id = ?
                """,
                (user_id, platform, external_id),
            ).fetchone()
            if existing:
                keep_refresh = (
                    refresh_token_enc
                    if refresh_token_enc is not None
                    else existing["refresh_token_enc"]
                )
                conn.execute(
                    """
                    UPDATE connected_accounts
                    SET display_name = ?, avatar_url = ?, scopes = ?,
                        access_token_enc = ?, refresh_token_enc = ?,
                        access_expires_at = ?, status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        display_name,
                        avatar_url,
                        scopes,
                        access_token_enc,
                        keep_refresh,
                        access_expires_at,
                        status,
                        now,
                        str(existing["id"]),
                    ),
                )
                acc_id = str(existing["id"])
            else:
                acc_id = str(uuid4())
                conn.execute(
                    """
                    INSERT INTO connected_accounts (
                        id, user_id, platform, external_id, display_name, avatar_url,
                        scopes, access_token_enc, refresh_token_enc, access_expires_at,
                        status, updated_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        acc_id,
                        user_id,
                        platform,
                        external_id,
                        display_name,
                        avatar_url,
                        scopes,
                        access_token_enc,
                        refresh_token_enc,
                        access_expires_at,
                        status,
                        now,
                        now,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM connected_accounts WHERE id = ?", (acc_id,)
            ).fetchone()
            assert row is not None
            return dict(row)

    def list_connected_accounts(
        self, user_id: str, *, platform: str | None = None
    ) -> list[dict[str, Any]]:
        with self.read() as conn:
            if platform:
                rows = conn.execute(
                    """
                    SELECT id, user_id, platform, external_id, display_name, avatar_url,
                           scopes, access_expires_at, status, updated_at, created_at
                    FROM connected_accounts
                    WHERE user_id = ? AND platform = ?
                    ORDER BY updated_at DESC
                    """,
                    (user_id, platform),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, user_id, platform, external_id, display_name, avatar_url,
                           scopes, access_expires_at, status, updated_at, created_at
                    FROM connected_accounts
                    WHERE user_id = ?
                    ORDER BY platform, updated_at DESC
                    """,
                    (user_id,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_connected_account_secret(
        self, user_id: str, platform: str, external_id: str
    ) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute(
                """
                SELECT * FROM connected_accounts
                WHERE user_id = ? AND platform = ? AND external_id = ?
                """,
                (user_id, platform, external_id),
            ).fetchone()
            return dict(row) if row else None

    def update_connected_tokens(
        self,
        account_id: str,
        *,
        access_token_enc: str,
        refresh_token_enc: str | None,
        access_expires_at: str | None,
        status: str = "connected",
    ) -> None:
        now = fmt_utc(utc_now())
        with self.tx() as conn:
            if refresh_token_enc is not None:
                conn.execute(
                    """
                    UPDATE connected_accounts
                    SET access_token_enc = ?, refresh_token_enc = ?,
                        access_expires_at = ?, status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (access_token_enc, refresh_token_enc, access_expires_at, status,
                     now, account_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE connected_accounts
                    SET access_token_enc = ?, access_expires_at = ?,
                        status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (access_token_enc, access_expires_at, status, now, account_id),
                )

    def disconnect_account(self, user_id: str, account_id: str) -> bool:
        with self.tx() as conn:
            cur = conn.execute(
                "DELETE FROM connected_accounts WHERE id = ? AND user_id = ?",
                (account_id, user_id),
            )
            return cur.rowcount > 0

    def delete_facebook_data_by_external_user(
        self, external_user_id: str, confirmation_code: str
    ) -> int:
        now = fmt_utc(utc_now())
        with self.tx() as conn:
            cur = conn.execute(
                """
                DELETE FROM connected_accounts
                WHERE platform = 'facebook' AND external_id = ?
                """,
                (external_user_id,),
            )
            conn.execute(
                """
                INSERT INTO deletion_requests (
                    confirmation_code, platform, external_user_id, status, created_at
                ) VALUES (?, 'facebook', ?, 'completed', ?)
                """,
                (confirmation_code, external_user_id, now),
            )
            return cur.rowcount

    # --- Facebook Pages ---

    def replace_facebook_pages(
        self,
        *,
        user_id: str,
        fb_account_id: str,
        pages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Sync all Facebook Pages discovered for a user account (auto-list)."""
        now = fmt_utc(utc_now())
        seen_ids: set[str] = set()
        with self.tx() as conn:
            for p in pages:
                page_id = str(p["page_id"])
                seen_ids.add(page_id)
                existing = conn.execute(
                    "SELECT id FROM facebook_pages WHERE user_id = ? AND page_id = ?",
                    (user_id, page_id),
                ).fetchone()
                tasks_json = json.dumps(p.get("tasks", []), ensure_ascii=False)
                if existing:
                    conn.execute(
                        """
                        UPDATE facebook_pages
                        SET fb_account_id = ?, name = ?, category = ?, tasks_json = ?,
                            page_token_enc = ?, is_active = 1, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            fb_account_id,
                            str(p["name"]),
                            str(p.get("category") or ""),
                            tasks_json,
                            str(p["page_token_enc"]),
                            now,
                            str(existing["id"]),
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO facebook_pages (
                            id, user_id, fb_account_id, page_id, name, category,
                            tasks_json, page_token_enc, is_active, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                        """,
                        (
                            str(uuid4()),
                            user_id,
                            fb_account_id,
                            page_id,
                            str(p["name"]),
                            str(p.get("category") or ""),
                            tasks_json,
                            str(p["page_token_enc"]),
                            now,
                        ),
                    )
            if seen_ids:
                placeholders = ",".join("?" for _ in seen_ids)
                conn.execute(
                    f"""
                    UPDATE facebook_pages SET is_active = 0, updated_at = ?
                    WHERE user_id = ? AND fb_account_id = ?
                      AND page_id NOT IN ({placeholders})
                    """,
                    (now, user_id, fb_account_id, *seen_ids),
                )
            else:
                conn.execute(
                    """
                    UPDATE facebook_pages SET is_active = 0, updated_at = ?
                    WHERE user_id = ? AND fb_account_id = ?
                    """,
                    (now, user_id, fb_account_id),
                )
            rows = conn.execute(
                """
                SELECT page_id, name, category, tasks_json, fb_account_id, is_active, updated_at
                FROM facebook_pages
                WHERE user_id = ? AND is_active = 1
                ORDER BY name COLLATE NOCASE
                """,
                (user_id,),
            ).fetchall()
            return [
                {
                    "page_id": str(r["page_id"]),
                    "name": str(r["name"]),
                    "category": str(r["category"]),
                    "tasks": json.loads(str(r["tasks_json"])),
                    "fb_account_id": str(r["fb_account_id"]),
                    "updated_at": str(r["updated_at"]),
                }
                for r in rows
            ]

    def list_facebook_pages(self, user_id: str) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                """
                SELECT page_id, name, category, tasks_json, fb_account_id, updated_at
                FROM facebook_pages
                WHERE user_id = ? AND is_active = 1
                ORDER BY name COLLATE NOCASE
                """,
                (user_id,),
            ).fetchall()
            return [
                {
                    "page_id": str(r["page_id"]),
                    "name": str(r["name"]),
                    "category": str(r["category"]),
                    "tasks": json.loads(str(r["tasks_json"])),
                    "fb_account_id": str(r["fb_account_id"]),
                    "updated_at": str(r["updated_at"]),
                }
                for r in rows
            ]

    def get_facebook_page_secret(self, user_id: str, page_id: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute(
                """
                SELECT * FROM facebook_pages
                WHERE user_id = ? AND page_id = ? AND is_active = 1
                """,
                (user_id, page_id),
            ).fetchone()
            return dict(row) if row else None

    # --- Onboarding tracker (Admin) ---

    def list_onboarding(self) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT * FROM onboarding_tracker ORDER BY updated_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def add_onboarding_entry(
        self,
        *,
        email: str,
        platform: str,
        platform_handle: str,
        status: str,
        note: str,
        updated_by: str,
    ) -> dict[str, Any]:
        oid = str(uuid4())
        now = fmt_utc(utc_now())
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO onboarding_tracker (
                    id, email, platform, platform_handle, status, note,
                    updated_by, updated_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (oid, email.strip().lower(), platform, platform_handle.strip(),
                 status, note.strip(), updated_by, now, now),
            )
            row = conn.execute("SELECT * FROM onboarding_tracker WHERE id = ?", (oid,)).fetchone()
            assert row is not None
            return dict(row)

    def update_onboarding_entry(
        self,
        entry_id: str,
        *,
        status: str | None,
        note: str | None,
        updated_by: str,
    ) -> dict[str, Any] | None:
        now = fmt_utc(utc_now())
        with self.tx() as conn:
            row = conn.execute(
                "SELECT * FROM onboarding_tracker WHERE id = ?", (entry_id,)
            ).fetchone()
            if not row:
                return None
            new_status = status if status is not None else str(row["status"])
            new_note = note if note is not None else str(row["note"])
            conn.execute(
                """
                UPDATE onboarding_tracker
                SET status = ?, note = ?, updated_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_status, new_note, updated_by, now, entry_id),
            )
            updated = conn.execute(
                "SELECT * FROM onboarding_tracker WHERE id = ?", (entry_id,)
            ).fetchone()
            return dict(updated) if updated else None

    def mark_onboarding_connected(self, email: str, platform: str) -> None:
        now = fmt_utc(utc_now())
        with self.tx() as conn:
            conn.execute(
                """
                UPDATE onboarding_tracker
                SET status = 'connected', updated_at = ?
                WHERE email = ? AND platform = ? AND status != 'connected'
                """,
                (now, email.strip().lower(), platform),
            )

    # --- Audit log ---

    def log_audit(
        self,
        *,
        actor_user_id: str | None,
        action: str,
        target_type: str,
        target_id: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO audit_log (
                    actor_user_id, action, target_type, target_id, detail_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    actor_user_id,
                    action,
                    target_type,
                    target_id,
                    json.dumps(detail or {}, ensure_ascii=False),
                    fmt_utc(utc_now()),
                ),
            )

    def list_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["detail"] = json.loads(str(d.pop("detail_json", "{}")))
                out.append(d)
            return out

    def get_deletion_request(self, confirmation_code: str) -> dict[str, Any] | None:
        with self.read() as conn:
            row = conn.execute(
                "SELECT * FROM deletion_requests WHERE confirmation_code = ?",
                (confirmation_code,),
            ).fetchone()
            return dict(row) if row else None

    # --- Activity & Security Telemetry ---

    def log_activity(
        self,
        *,
        user_id: str | None,
        client_ip: str,
        category: str,
        event_name: str,
        meta: dict[str, Any] | None = None,
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                """
                INSERT INTO activity_events (
                    user_id, client_ip, category, event_name, meta_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    client_ip[:64],
                    category,
                    event_name[:80],
                    json.dumps(meta or {}, ensure_ascii=False),
                    fmt_utc(utc_now()),
                ),
            )

    def list_activity(
        self, *, category: str | None = None, limit: int = 150
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 500))
        with self.read() as conn:
            if category:
                rows = conn.execute(
                    """
                    SELECT a.id, a.user_id, u.email AS user_email, a.client_ip,
                           a.category, a.event_name, a.meta_json, a.created_at
                    FROM activity_events a
                    LEFT JOIN users u ON u.id = a.user_id
                    WHERE a.category = ?
                    ORDER BY a.id DESC LIMIT ?
                    """,
                    (category, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT a.id, a.user_id, u.email AS user_email, a.client_ip,
                           a.category, a.event_name, a.meta_json, a.created_at
                    FROM activity_events a
                    LEFT JOIN users u ON u.id = a.user_id
                    ORDER BY a.id DESC LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["meta"] = json.loads(str(d.pop("meta_json", "{}")))
                out.append(d)
            return out

    def count_activity_alerts(self) -> dict[str, int]:
        with self.read() as conn:
            rows = conn.execute(
                "SELECT category, COUNT(*) AS c FROM activity_events GROUP BY category"
            ).fetchall()
            counts = {str(r["category"]): int(r["c"]) for r in rows}
            return {
                "security": counts.get("security", 0),
                "file_integrity": counts.get("file_integrity", 0),
                "ui_click": counts.get("ui_click", 0),
                "job": counts.get("job", 0),
            }
