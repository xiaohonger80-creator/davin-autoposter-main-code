"""Repository containing every SQL statement in the application."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from autoposter.core.models import (
    AccountRecord,
    AccountStatus,
    AdapterKind,
    CommitState,
    EventRecord,
    JobStatus,
    MediaInfo,
    Platform,
    PostDetail,
    PostRecord,
    PostSource,
    Privacy,
    TargetRecord,
)
from autoposter.core.states import WAITING_STATUSES, validate_transition
from autoposter.db.connection import read_connection, write_transaction


def _row_to_account(row: sqlite3.Row) -> AccountRecord:
    return AccountRecord(
        id=int(row["id"]),
        platform=Platform(row["platform"]),
        external_id=str(row["external_id"]),
        display_name=str(row["display_name"]),
        is_default=bool(row["is_default"]),
        status=AccountStatus(row["status"]),
        created_at=str(row["created_at"]),
    )


def _row_to_post(row: sqlite3.Row) -> PostRecord:
    probe_raw = row["probe_json"]
    probe = MediaInfo.model_validate_json(str(probe_raw)) if probe_raw is not None else None
    return PostRecord(
        id=str(row["id"]),
        idempotency_key=str(row["idempotency_key"]),
        source=PostSource(row["source"]),
        video_path=str(row["video_path"]),
        video_sha256=str(row["video_sha256"]),
        video_size=int(row["video_size"]),
        thumbnail_path=str(row["thumbnail_path"]) if row["thumbnail_path"] is not None else None,
        title=str(row["title"]),
        description=str(row["description"]),
        hashtags=json.loads(str(row["hashtags_json"])),
        privacy=Privacy(row["privacy"]),
        ai_generated=bool(row["ai_generated"]),
        probe=probe,
        scheduled_at=str(row["scheduled_at"]) if row["scheduled_at"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_target(row: sqlite3.Row) -> TargetRecord:
    return TargetRecord(
        id=str(row["id"]),
        post_id=str(row["post_id"]),
        account_id=int(row["account_id"]),
        platform=Platform(row["platform"]),
        adapter=AdapterKind(row["adapter"]),
        options=json.loads(str(row["options_json"])),
        dry_run=bool(row["dry_run"]),
        effective_privacy=(
            str(row["effective_privacy"]) if row["effective_privacy"] is not None else None
        ),
        status=JobStatus(row["status"]),
        pause_reason=str(row["pause_reason"]) if row["pause_reason"] is not None else None,
        commit_state=CommitState(row["commit_state"]),
        session_ref=str(row["session_ref"]) if row["session_ref"] is not None else None,
        session_expires_at=(
            str(row["session_expires_at"]) if row["session_expires_at"] is not None else None
        ),
        bytes_sent=int(row["bytes_sent"]),
        platform_post_id=(
            str(row["platform_post_id"]) if row["platform_post_id"] is not None else None
        ),
        platform_url=str(row["platform_url"]) if row["platform_url"] is not None else None,
        published_at=str(row["published_at"]) if row["published_at"] is not None else None,
        retry_count=int(row["retry_count"]),
        next_retry_at=str(row["next_retry_at"]) if row["next_retry_at"] is not None else None,
        last_error_code=str(row["last_error_code"]) if row["last_error_code"] is not None else None,
        last_error=str(row["last_error"]) if row["last_error"] is not None else None,
        lease_owner=str(row["lease_owner"]) if row["lease_owner"] is not None else None,
        lease_expires_at=(
            str(row["lease_expires_at"]) if row["lease_expires_at"] is not None else None
        ),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_event(row: sqlite3.Row) -> EventRecord:
    data_raw = row["data_json"]
    return EventRecord(
        id=int(row["id"]),
        target_id=str(row["target_id"]),
        at=str(row["at"]),
        from_status=str(row["from_status"]) if row["from_status"] is not None else None,
        to_status=str(row["to_status"]) if row["to_status"] is not None else None,
        message=str(row["message"]),
        data=json.loads(str(data_raw)) if data_raw is not None else None,
    )


def get_schema_version(db_path: Path) -> int | None:
    with read_connection(db_path) as conn:
        row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        if row is None or row["v"] is None:
            return None
        return int(row["v"])


def get_setting(db_path: Path, key: str, default: Any = None) -> Any:
    with read_connection(db_path) as conn:
        row = conn.execute("SELECT value_json FROM app_settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        return json.loads(str(row["value_json"]))


def set_setting(db_path: Path, key: str, value: Any, now_utc: str) -> None:
    encoded = json.dumps(value, ensure_ascii=False)
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO app_settings (key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (key, encoded, now_utc),
        )


def _get_or_create_account_conn(
    conn: sqlite3.Connection,
    platform: Platform,
    external_id: str | None,
    now_utc: str,
) -> AccountRecord:
    if external_id is not None:
        row = conn.execute(
            "SELECT * FROM accounts WHERE platform = ? AND external_id = ?",
            (platform.value, external_id),
        ).fetchone()
        if row is not None:
            return _row_to_account(row)
        target_ext_id = external_id
        display = f"{platform.value.title()} ({external_id}) - not connected"
    else:
        default_row = conn.execute(
            "SELECT * FROM accounts WHERE platform = ? AND is_default = 1",
            (platform.value,),
        ).fetchone()
        if default_row is not None:
            return _row_to_account(default_row)
        target_ext_id = "default"
        display = f"Default {platform.value.title()} (not connected)"

    has_default = conn.execute(
        "SELECT 1 FROM accounts WHERE platform = ? AND is_default = 1",
        (platform.value,),
    ).fetchone()
    is_default = 0 if has_default is not None else 1

    conn.execute(
        """
        INSERT INTO accounts (platform, external_id, display_name, is_default, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            platform.value,
            target_ext_id,
            display,
            is_default,
            AccountStatus.REAUTH_REQUIRED.value,
            now_utc,
        ),
    )
    created = conn.execute(
        "SELECT * FROM accounts WHERE platform = ? AND external_id = ?",
        (platform.value, target_ext_id),
    ).fetchone()
    assert created is not None
    return _row_to_account(created)


def get_or_create_account(
    db_path: Path,
    platform: Platform,
    external_id: str | None,
    now_utc: str,
) -> AccountRecord:
    """Lookup an account or create a reauth_required placeholder (Phase 0)."""
    with write_transaction(db_path) as conn:
        return _get_or_create_account_conn(conn, platform, external_id, now_utc)


def get_post_by_idempotency_key(db_path: Path, key: str) -> PostRecord | None:
    with read_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM posts WHERE idempotency_key = ?", (key,)).fetchone()
        return _row_to_post(row) if row is not None else None


def find_posts_by_video_hash(db_path: Path, video_sha256: str) -> list[PostRecord]:
    with read_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM posts WHERE video_sha256 = ? ORDER BY created_at DESC",
            (video_sha256,),
        ).fetchall()
        return [_row_to_post(row) for row in rows]


def create_post_with_targets(
    db_path: Path,
    *,
    post_id: str,
    idempotency_key: str,
    source: PostSource,
    video_path: str,
    video_sha256: str,
    video_size: int,
    thumbnail_path: str | None,
    title: str,
    description: str,
    hashtags: list[str],
    privacy: Privacy,
    ai_generated: bool,
    probe: MediaInfo | None,
    scheduled_at: str | None,
    targets_spec: list[dict[str, Any]],
    now_utc: str,
) -> tuple[PostDetail, bool]:
    """Atomically insert a post, its targets, and initial events.

    Returns (PostDetail, deduplicated). If idempotency_key already exists,
    returns the existing post detail without creating duplicates.
    """
    with write_transaction(db_path) as conn:
        existing = conn.execute(
            "SELECT id FROM posts WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()
        if existing is not None:
            detail = _load_post_detail_conn(conn, str(existing["id"]))
            assert detail is not None
            return detail.model_copy(update={"deduplicated": True}), True

        duplicate_row = conn.execute(
            "SELECT id FROM posts WHERE video_sha256 = ? ORDER BY created_at DESC LIMIT 1",
            (video_sha256,),
        ).fetchone()
        has_dup_hash = duplicate_row is not None
        prior_post_id = str(duplicate_row["id"]) if duplicate_row is not None else None

        conn.execute(
            """
            INSERT INTO posts (
                id, idempotency_key, source, video_path, video_sha256, video_size,
                thumbnail_path, title, description, hashtags_json, privacy,
                ai_generated, probe_json, scheduled_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                post_id,
                idempotency_key,
                source.value,
                video_path,
                video_sha256,
                video_size,
                thumbnail_path,
                title,
                description,
                json.dumps(hashtags, ensure_ascii=False),
                privacy.value,
                1 if ai_generated else 0,
                probe.model_dump_json() if probe is not None else None,
                scheduled_at,
                now_utc,
                now_utc,
            ),
        )

        for spec in targets_spec:
            platform = Platform(spec["platform"])
            account = _get_or_create_account_conn(conn, platform, spec.get("account_ext"), now_utc)
            status = JobStatus(spec["status"])
            pause_reason: str | None = spec.get("pause_reason")
            is_dry_target = bool(spec.get("dry_run", False))
            event_message = str(spec["event_message"])
            if has_dup_hash and not is_dry_target and status == JobStatus.QUEUED:
                status = JobStatus.PAUSED_USER_ACTION
                pause_reason = "duplicate_warning"
                event_message = (
                    "Paused: identical video file (SHA-256) already exists in post "
                    f"{prior_post_id}. Confirm before posting again."
                )
            if status == JobStatus.PAUSED_USER_ACTION and not pause_reason:
                raise ValueError("paused_user_action target requires pause_reason")

            conn.execute(
                """
                INSERT INTO post_targets (
                    id, post_id, account_id, platform, adapter, options_json,
                    dry_run, effective_privacy, status, pause_reason,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    spec["id"],
                    post_id,
                    account.id,
                    platform.value,
                    AdapterKind(spec.get("adapter", AdapterKind.OFFICIAL)).value,
                    json.dumps(spec.get("options", {}), ensure_ascii=False),
                    1 if spec.get("dry_run", False) else 0,
                    spec.get("effective_privacy"),
                    status.value,
                    pause_reason,
                    now_utc,
                    now_utc,
                ),
            )
            conn.execute(
                """
                INSERT INTO target_events (
                    target_id, at, from_status, to_status, message, data_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    spec["id"],
                    now_utc,
                    None,
                    status.value,
                    event_message,
                    json.dumps(spec.get("event_data"), ensure_ascii=False)
                    if spec.get("event_data") is not None
                    else None,
                ),
            )

        detail = _load_post_detail_conn(conn, post_id)
        assert detail is not None
        return detail.model_copy(update={"duplicate_video_warning": has_dup_hash}), False


def _load_post_detail_conn(conn: sqlite3.Connection, post_id: str) -> PostDetail | None:
    post_row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
    if post_row is None:
        return None
    target_rows = conn.execute(
        "SELECT * FROM post_targets WHERE post_id = ? ORDER BY platform, id", (post_id,)
    ).fetchall()
    targets = [_row_to_target(row) for row in target_rows]
    events_by_target: dict[str, list[EventRecord]] = {}
    for target in targets:
        event_rows = conn.execute(
            "SELECT * FROM target_events WHERE target_id = ? ORDER BY id", (target.id,)
        ).fetchall()
        events_by_target[target.id] = [_row_to_event(r) for r in event_rows]
    return PostDetail(
        post=_row_to_post(post_row),
        targets=targets,
        events_by_target=events_by_target,
    )


def get_post_detail(db_path: Path, identifier: str) -> PostDetail | None:
    """Fetch a post detail by post ID or by one of its target IDs."""
    with read_connection(db_path) as conn:
        detail = _load_post_detail_conn(conn, identifier)
        if detail is not None:
            return detail
        row = conn.execute(
            "SELECT post_id FROM post_targets WHERE id = ?", (identifier,)
        ).fetchone()
        if row is None:
            return None
        return _load_post_detail_conn(conn, str(row["post_id"]))


def get_target(db_path: Path, target_id: str) -> TargetRecord | None:
    with read_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM post_targets WHERE id = ?", (target_id,)).fetchone()
        return _row_to_target(row) if row is not None else None


def list_posts(
    db_path: Path,
    *,
    status: JobStatus | None = None,
    limit: int = 100,
) -> list[PostDetail]:
    with read_connection(db_path) as conn:
        if status is None:
            rows = conn.execute(
                "SELECT id FROM posts ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT DISTINCT p.id
                FROM posts p
                JOIN post_targets t ON t.post_id = p.id
                WHERE t.status = ?
                ORDER BY p.created_at DESC
                LIMIT ?
                """,
                (status.value, limit),
            ).fetchall()
        details: list[PostDetail] = []
        for row in rows:
            detail = _load_post_detail_conn(conn, str(row["id"]))
            if detail is not None:
                details.append(detail)
        return details


def claim_next_target(
    db_path: Path,
    *,
    worker_id: str,
    now_utc: str,
    lease_until_utc: str,
) -> TargetRecord | None:
    """Atomically claim at most one eligible queued target per platform."""
    with write_transaction(db_path) as conn:
        row = conn.execute(
            """
            UPDATE post_targets
            SET status = 'validating', lease_owner = :worker, lease_expires_at = :lease_until,
                updated_at = :now
            WHERE id = (
              SELECT t.id FROM post_targets t JOIN posts p ON p.id = t.post_id
              WHERE t.status = 'queued'
                AND (p.scheduled_at  IS NULL OR p.scheduled_at  <= :now)
                AND (t.next_retry_at IS NULL OR t.next_retry_at <= :now)
                AND NOT EXISTS (
                  SELECT 1 FROM post_targets a
                  WHERE a.platform = t.platform AND a.status IN ('validating','uploading'))
              ORDER BY COALESCE(p.scheduled_at, p.created_at), t.id
              LIMIT 1)
            RETURNING *
            """,
            {"worker": worker_id, "lease_until": lease_until_utc, "now": now_utc},
        ).fetchone()
        if row is None:
            return None
        target = _row_to_target(row)
        conn.execute(
            """
            INSERT INTO target_events (target_id, at, from_status, to_status, message, data_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                target.id,
                now_utc,
                JobStatus.QUEUED.value,
                JobStatus.VALIDATING.value,
                f"Claimed by worker {worker_id}",
                None,
            ),
        )
        return target


def transition_target_status(
    db_path: Path,
    target_id: str,
    to_status: JobStatus,
    *,
    now_utc: str,
    message: str,
    pause_reason: str | None = None,
    published_at: str | None = None,
    last_error_code: str | None = None,
    last_error: str | None = None,
    data: dict[str, Any] | None = None,
) -> TargetRecord:
    """Validate and apply a status transition, appending a target_events row."""
    with write_transaction(db_path) as conn:
        row = conn.execute("SELECT * FROM post_targets WHERE id = ?", (target_id,)).fetchone()
        if row is None:
            raise LookupError(f"Target '{target_id}' not found.")
        current = JobStatus(row["status"])
        validate_transition(
            current,
            to_status,
            pause_reason=pause_reason,
            published_at=published_at,
        )
        updated_row = conn.execute(
            """
            UPDATE post_targets
            SET status = ?,
                pause_reason = ?,
                published_at = COALESCE(?, published_at),
                last_error_code = ?,
                last_error = ?,
                lease_owner = CASE
                    WHEN ? IN (
                        'queued','paused_user_action','needs_review',
                        'failed','skipped','published'
                    ) THEN NULL
                    ELSE lease_owner
                END,
                lease_expires_at = CASE
                    WHEN ? IN (
                        'queued','paused_user_action','needs_review',
                        'failed','skipped','published'
                    ) THEN NULL
                    ELSE lease_expires_at
                END,
                updated_at = ?
            WHERE id = ?
            RETURNING *
            """,
            (
                to_status.value,
                pause_reason if to_status == JobStatus.PAUSED_USER_ACTION else None,
                published_at,
                last_error_code,
                last_error,
                to_status.value,
                to_status.value,
                now_utc,
                target_id,
            ),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO target_events (target_id, at, from_status, to_status, message, data_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                target_id,
                now_utc,
                current.value,
                to_status.value,
                message,
                json.dumps(data, ensure_ascii=False) if data is not None else None,
            ),
        )
        assert updated_row is not None
        return _row_to_target(updated_row)


def cancel_waiting_targets(
    db_path: Path,
    identifier: str,
    *,
    now_utc: str,
    reason: str = "Cancelled by user",
) -> tuple[list[TargetRecord], list[TargetRecord]]:
    """Skip all waiting targets matching a post_id or target_id.

    Returns (skipped_targets, untouched_targets). Raises LookupError if unknown ID.
    """
    with write_transaction(db_path) as conn:
        post_row = conn.execute("SELECT id FROM posts WHERE id = ?", (identifier,)).fetchone()
        if post_row is not None:
            rows = conn.execute(
                "SELECT * FROM post_targets WHERE post_id = ? ORDER BY platform, id",
                (identifier,),
            ).fetchall()
        else:
            single = conn.execute(
                "SELECT * FROM post_targets WHERE id = ?", (identifier,)
            ).fetchall()
            if not single:
                raise LookupError(f"No post or target found with ID '{identifier}'.")
            rows = single

        skipped: list[TargetRecord] = []
        untouched: list[TargetRecord] = []
        for row in rows:
            current = JobStatus(row["status"])
            if current in WAITING_STATUSES:
                validate_transition(current, JobStatus.SKIPPED)
                updated = conn.execute(
                    """
                    UPDATE post_targets
                    SET status = 'skipped', pause_reason = NULL,
                        lease_owner = NULL, lease_expires_at = NULL, updated_at = ?
                    WHERE id = ?
                    RETURNING *
                    """,
                    (now_utc, str(row["id"])),
                ).fetchone()
                conn.execute(
                    """
                    INSERT INTO target_events
                        (target_id, at, from_status, to_status, message, data_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(row["id"]),
                        now_utc,
                        current.value,
                        JobStatus.SKIPPED.value,
                        reason,
                        None,
                    ),
                )
                assert updated is not None
                skipped.append(_row_to_target(updated))
            else:
                untouched.append(_row_to_target(row))
        return skipped, untouched


def append_event(
    db_path: Path,
    target_id: str,
    *,
    now_utc: str,
    message: str,
    from_status: str | None = None,
    to_status: str | None = None,
    data: dict[str, Any] | None = None,
) -> None:
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO target_events (target_id, at, from_status, to_status, message, data_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                target_id,
                now_utc,
                from_status,
                to_status,
                message,
                json.dumps(data, ensure_ascii=False) if data is not None else None,
            ),
        )


def list_accounts(db_path: Path, platform: Platform | None = None) -> list[AccountRecord]:
    with read_connection(db_path) as conn:
        if platform is None:
            rows = conn.execute("SELECT * FROM accounts ORDER BY platform, id").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM accounts WHERE platform = ? ORDER BY id",
                (platform.value,),
            ).fetchall()
        return [_row_to_account(r) for r in rows]


def get_account_by_id(db_path: Path, account_id: int) -> AccountRecord | None:
    with read_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return _row_to_account(row) if row is not None else None


def upsert_account(
    db_path: Path,
    *,
    platform: Platform,
    external_id: str,
    display_name: str,
    status: AccountStatus = AccountStatus.CONNECTED,
    make_default: bool = True,
    now_utc: str,
) -> AccountRecord:
    """Create or update a connected account; replaces Phase 0 placeholder default safely."""
    with write_transaction(db_path) as conn:
        existing = conn.execute(
            "SELECT * FROM accounts WHERE platform = ? AND external_id = ?",
            (platform.value, external_id),
        ).fetchone()
        if make_default:
            conn.execute(
                "UPDATE accounts SET is_default = 0 WHERE platform = ? AND is_default = 1",
                (platform.value,),
            )
        if existing is not None:
            conn.execute(
                """
                UPDATE accounts
                SET display_name = ?, status = ?, is_default = ?
                WHERE id = ?
                """,
                (
                    display_name,
                    status.value,
                    1 if make_default else int(existing["is_default"]),
                    int(existing["id"]),
                ),
            )
            account_id = int(existing["id"])
        else:
            has_default = conn.execute(
                "SELECT 1 FROM accounts WHERE platform = ? AND is_default = 1",
                (platform.value,),
            ).fetchone()
            is_def = 1 if (make_default or has_default is None) else 0
            cur = conn.execute(
                """
                INSERT INTO accounts
                    (platform, external_id, display_name, is_default, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (platform.value, external_id, display_name, is_def, status.value, now_utc),
            )
            assert cur.lastrowid is not None
            account_id = int(cur.lastrowid)

        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        assert row is not None
        return _row_to_account(row)


def set_account_status(db_path: Path, account_id: int, status: AccountStatus) -> None:
    with write_transaction(db_path) as conn:
        conn.execute(
            "UPDATE accounts SET status = ? WHERE id = ?",
            (status.value, account_id),
        )


def set_default_account(db_path: Path, account_id: int) -> AccountRecord:
    """Mark one connected account as the default for its platform."""
    with write_transaction(db_path) as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None:
            raise LookupError(f"Account {account_id} not found.")
        platform = str(row["platform"])
        conn.execute(
            "UPDATE accounts SET is_default = 0 WHERE platform = ?",
            (platform,),
        )
        conn.execute(
            "UPDATE accounts SET is_default = 1 WHERE id = ?",
            (account_id,),
        )
        updated = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        assert updated is not None
        return _row_to_account(updated)


def has_other_active_post_for_path(
    db_path: Path, video_path: str, *, exclude_post_id: str
) -> bool:
    """Return True if another post referencing the same file still has unfinished targets."""
    with read_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT 1 FROM posts p
            JOIN post_targets t ON t.post_id = p.id
            WHERE p.video_path = ?
              AND p.id != ?
              AND t.status NOT IN ('published', 'skipped')
            LIMIT 1
            """,
            (video_path, exclude_post_id),
        ).fetchone()
        return row is not None


def update_post_video_path(
    db_path: Path,
    post_id: str,
    new_video_path: str,
    *,
    target_id_for_event: str | None = None,
    event_message: str | None = None,
    now_utc: str,
) -> None:
    """Update a post's stored video path after moving it to the Posted folder."""
    with write_transaction(db_path) as conn:
        conn.execute(
            "UPDATE posts SET video_path = ?, updated_at = ? WHERE id = ?",
            (new_video_path, now_utc, post_id),
        )
        if target_id_for_event and event_message:
            conn.execute(
                """
                INSERT INTO target_events (target_id, at, from_status, to_status, message)
                VALUES (?, ?, 'published', 'published', ?)
                """,
                (target_id_for_event, now_utc, event_message),
            )


def add_facebook_target_to_post(
    db_path: Path,
    *,
    post_id: str,
    target_id: str,
    page_external_id: str,
    options: dict[str, Any],
    effective_privacy: str,
    dry_run: bool,
    status: JobStatus,
    pause_reason: str | None = None,
    now_utc: str,
    event_message: str,
) -> TargetRecord:
    """Attach an extra Facebook Page target to an existing post (no duplicate warning)."""
    eff_pause = (
        pause_reason
        if status == JobStatus.PAUSED_USER_ACTION and pause_reason
        else ("duplicate_warning" if status == JobStatus.PAUSED_USER_ACTION else None)
    )
    with write_transaction(db_path) as conn:
        account = _get_or_create_account_conn(
            conn, Platform.FACEBOOK, page_external_id, now_utc
        )
        conn.execute(
            """
            INSERT INTO post_targets (
                id, post_id, account_id, platform, adapter, options_json,
                dry_run, effective_privacy, status, pause_reason,
                commit_state, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'none', ?, ?)
            """,
            (
                target_id,
                post_id,
                account.id,
                Platform.FACEBOOK.value,
                AdapterKind.OFFICIAL.value,
                json.dumps(options, ensure_ascii=False),
                1 if dry_run else 0,
                effective_privacy,
                status.value,
                eff_pause,
                now_utc,
                now_utc,
            ),
        )
        conn.execute(
            """
            INSERT INTO target_events (target_id, at, from_status, to_status, message)
            VALUES (?, ?, NULL, ?, ?)
            """,
            (target_id, now_utc, status.value, event_message),
        )
        row = conn.execute("SELECT * FROM post_targets WHERE id = ?", (target_id,)).fetchone()
        assert row is not None
        return _row_to_target(row)


def save_oauth_token(
    db_path: Path,
    *,
    account_id: int,
    kind: str,
    access_token_enc: bytes,
    refresh_token_enc: bytes | None,
    scopes: str,
    access_expires_at: str | None,
    refresh_expires_at: str | None,
    now_utc: str,
    account_status: AccountStatus | None = None,
) -> None:
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO oauth_tokens (
                account_id, kind, access_token_enc, refresh_token_enc,
                scopes, access_expires_at, refresh_expires_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, kind) DO UPDATE SET
                access_token_enc = excluded.access_token_enc,
                refresh_token_enc = COALESCE(
                    excluded.refresh_token_enc, oauth_tokens.refresh_token_enc
                ),
                scopes = excluded.scopes,
                access_expires_at = excluded.access_expires_at,
                refresh_expires_at = COALESCE(
                    excluded.refresh_expires_at, oauth_tokens.refresh_expires_at
                ),
                updated_at = excluded.updated_at
            """,
            (
                account_id,
                kind,
                access_token_enc,
                refresh_token_enc,
                scopes,
                access_expires_at,
                refresh_expires_at,
                now_utc,
            ),
        )
        if account_status is not None:
            conn.execute(
                "UPDATE accounts SET status = ? WHERE id = ?",
                (account_status.value, account_id),
            )


def get_oauth_token(db_path: Path, account_id: int, kind: str = "user") -> dict[str, Any] | None:
    with read_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM oauth_tokens WHERE account_id = ? AND kind = ?",
            (account_id, kind),
        ).fetchone()
        if row is None:
            return None
        return {
            "account_id": int(row["account_id"]),
            "kind": str(row["kind"]),
            "access_token_enc": bytes(row["access_token_enc"]),
            "refresh_token_enc": (
                bytes(row["refresh_token_enc"]) if row["refresh_token_enc"] is not None else None
            ),
            "scopes": str(row["scopes"]),
            "access_expires_at": (
                str(row["access_expires_at"]) if row["access_expires_at"] is not None else None
            ),
            "refresh_expires_at": (
                str(row["refresh_expires_at"]) if row["refresh_expires_at"] is not None else None
            ),
            "updated_at": str(row["updated_at"]),
        }


def list_expiring_tokens(db_path: Path, cutoff_utc: str) -> list[dict[str, Any]]:
    with read_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT a.id AS account_id, a.platform, a.display_name, t.kind, t.access_expires_at
            FROM oauth_tokens t
            JOIN accounts a ON a.id = t.account_id
            WHERE t.access_expires_at IS NOT NULL
              AND t.access_expires_at <= ?
              AND a.status != 'disabled'
            """,
            (cutoff_utc,),
        ).fetchall()
        return [dict(r) for r in rows]


def pause_account_for_reauth(
    db_path: Path,
    *,
    account_id: int,
    now_utc: str,
    message: str,
) -> int:
    """Mark account reauth_required and pause all its queued/validating/uploading jobs."""
    with write_transaction(db_path) as conn:
        conn.execute(
            "UPDATE accounts SET status = 'reauth_required' WHERE id = ?",
            (account_id,),
        )
        rows = conn.execute(
            """
            SELECT id, status FROM post_targets
            WHERE account_id = ? AND status IN ('queued', 'validating', 'uploading')
            """,
            (account_id,),
        ).fetchall()
        for row in rows:
            tid = str(row["id"])
            old_status = JobStatus(row["status"])
            validate_transition(
                old_status, JobStatus.PAUSED_USER_ACTION, pause_reason="reauth"
            )
            conn.execute(
                """
                UPDATE post_targets
                SET status = 'paused_user_action',
                    pause_reason = 'reauth',
                    last_error_code = 'auth_error',
                    last_error = ?,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (message, now_utc, tid),
            )
            conn.execute(
                """
                INSERT INTO target_events
                    (target_id, at, from_status, to_status, message, data_json)
                VALUES (?, ?, ?, 'paused_user_action', ?, NULL)
                """,
                (tid, now_utc, old_status.value, message),
            )
        return len(rows)


def get_target_session_uri_enc(db_path: Path, target_id: str) -> bytes | None:
    with read_connection(db_path) as conn:
        row = conn.execute(
            "SELECT session_uri_enc FROM post_targets WHERE id = ?", (target_id,)
        ).fetchone()
        if row is None or row["session_uri_enc"] is None:
            return None
        return bytes(row["session_uri_enc"])


def save_target_session(
    db_path: Path,
    target_id: str,
    *,
    session_uri_enc: bytes | None,
    session_ref: str | None,
    session_expires_at: str | None,
    now_utc: str,
) -> None:
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            UPDATE post_targets
            SET session_uri_enc = COALESCE(?, session_uri_enc),
                session_ref = COALESCE(?, session_ref),
                session_expires_at = COALESCE(?, session_expires_at),
                updated_at = ?
            WHERE id = ?
            """,
            (session_uri_enc, session_ref, session_expires_at, now_utc, target_id),
        )


def clear_target_session(db_path: Path, target_id: str, *, now_utc: str) -> None:
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            UPDATE post_targets
            SET session_uri_enc = NULL,
                session_ref = NULL,
                session_expires_at = NULL,
                bytes_sent = 0,
                commit_state = 'none',
                updated_at = ?
            WHERE id = ?
            """,
            (now_utc, target_id),
        )


def save_target_progress(db_path: Path, target_id: str, bytes_sent: int, *, now_utc: str) -> None:
    with write_transaction(db_path) as conn:
        conn.execute(
            "UPDATE post_targets SET bytes_sent = ?, updated_at = ? WHERE id = ?",
            (max(0, bytes_sent), now_utc, target_id),
        )


def set_target_commit_state(
    db_path: Path,
    target_id: str,
    commit_state: CommitState,
    *,
    now_utc: str,
) -> None:
    with write_transaction(db_path) as conn:
        conn.execute(
            "UPDATE post_targets SET commit_state = ?, updated_at = ? WHERE id = ?",
            (commit_state.value, now_utc, target_id),
        )


def update_target_result(
    db_path: Path,
    target_id: str,
    *,
    platform_post_id: str | None,
    platform_url: str | None,
    published_at: str | None,
    now_utc: str,
) -> None:
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            UPDATE post_targets
            SET platform_post_id = COALESCE(?, platform_post_id),
                platform_url = COALESCE(?, platform_url),
                published_at = COALESCE(?, published_at),
                updated_at = ?
            WHERE id = ?
            """,
            (platform_post_id, platform_url, published_at, now_utc, target_id),
        )


def update_target_options(
    db_path: Path,
    target_id: str,
    options: dict[str, Any],
    *,
    effective_privacy: str | None = None,
    now_utc: str,
) -> None:
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            UPDATE post_targets
            SET options_json = ?,
                effective_privacy = COALESCE(?, effective_privacy),
                updated_at = ?
            WHERE id = ?
            """,
            (
                json.dumps(options, ensure_ascii=False),
                effective_privacy,
                now_utc,
                target_id,
            ),
        )


def schedule_target_retry(
    db_path: Path,
    target_id: str,
    *,
    retry_count: int,
    next_retry_at: str,
    error_code: str,
    error_message: str,
    now_utc: str,
) -> TargetRecord:
    with write_transaction(db_path) as conn:
        row = conn.execute("SELECT status FROM post_targets WHERE id = ?", (target_id,)).fetchone()
        if row is None:
            raise LookupError(f"Target '{target_id}' not found.")
        current = JobStatus(row["status"])
        validate_transition(current, JobStatus.QUEUED)
        updated = conn.execute(
            """
            UPDATE post_targets
            SET status = 'queued',
                retry_count = ?,
                next_retry_at = ?,
                last_error_code = ?,
                last_error = ?,
                lease_owner = NULL,
                lease_expires_at = NULL,
                updated_at = ?
            WHERE id = ?
            RETURNING *
            """,
            (retry_count, next_retry_at, error_code, error_message, now_utc, target_id),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO target_events
                (target_id, at, from_status, to_status, message, data_json)
            VALUES (?, ?, ?, 'queued', ?, ?)
            """,
            (
                target_id,
                now_utc,
                current.value,
                f"Scheduled retry #{retry_count} at {next_retry_at}: {error_message}",
                json.dumps({"next_retry_at": next_retry_at, "code": error_code}),
            ),
        )
        assert updated is not None
        return _row_to_target(updated)


def renew_target_lease(
    db_path: Path,
    target_id: str,
    *,
    worker_id: str,
    lease_until_utc: str,
    now_utc: str,
) -> None:
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            UPDATE post_targets
            SET lease_expires_at = ?, updated_at = ?
            WHERE id = ? AND lease_owner = ?
            """,
            (lease_until_utc, now_utc, target_id, worker_id),
        )


def list_active_targets(db_path: Path) -> list[TargetRecord]:
    with read_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM post_targets WHERE status IN ('validating', 'uploading') ORDER BY id"
        ).fetchall()
        return [_row_to_target(r) for r in rows]


def list_pollable_targets(db_path: Path) -> list[TargetRecord]:
    with read_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM post_targets
            WHERE status = 'processing'
               OR (status = 'paused_user_action' AND pause_reason = 'tiktok_finish_in_app')
            ORDER BY updated_at ASC
            """
        ).fetchall()
        return [_row_to_target(r) for r in rows]


def list_due_queued_targets(
    db_path: Path, *, cutoff_utc: str
) -> list[tuple[TargetRecord, PostRecord]]:
    """Return queued targets whose scheduled_at is strictly older than cutoff_utc."""
    with read_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT t.id AS tid, p.id AS pid
            FROM post_targets t
            JOIN posts p ON p.id = t.post_id
            WHERE t.status = 'queued'
              AND p.scheduled_at IS NOT NULL
              AND p.scheduled_at < ?
            ORDER BY p.scheduled_at ASC, t.id ASC
            """,
            (cutoff_utc,),
        ).fetchall()
        results: list[tuple[TargetRecord, PostRecord]] = []
        for row in rows:
            t_row = conn.execute(
                "SELECT * FROM post_targets WHERE id = ?", (str(row["tid"]),)
            ).fetchone()
            p_row = conn.execute(
                "SELECT * FROM posts WHERE id = ?", (str(row["pid"]),)
            ).fetchone()
            if t_row is not None and p_row is not None:
                results.append((_row_to_target(t_row), _row_to_post(p_row)))
        return results


def update_post_scheduled_at(
    db_path: Path,
    post_id: str,
    scheduled_at_utc: str | None,
    *,
    now_utc: str,
) -> None:
    with write_transaction(db_path) as conn:
        conn.execute(
            "UPDATE posts SET scheduled_at = ?, updated_at = ? WHERE id = ?",
            (scheduled_at_utc, now_utc, post_id),
        )


def resolve_needs_review(
    db_path: Path,
    target_id: str,
    *,
    action: str,
    now_utc: str,
    live_url: str | None = None,
) -> TargetRecord:
    """Move a needs_review target: live | repost | skip."""
    with write_transaction(db_path) as conn:
        row = conn.execute("SELECT * FROM post_targets WHERE id = ?", (target_id,)).fetchone()
        if row is None:
            raise LookupError(f"Target '{target_id}' not found.")
        current = JobStatus(row["status"])
        if current != JobStatus.NEEDS_REVIEW:
            raise ValueError(
                f"Target '{target_id}' is '{current.value}', not 'needs_review'."
            )
        if action == "live":
            validate_transition(current, JobStatus.PUBLISHED, published_at=now_utc)
            updated = conn.execute(
                """
                UPDATE post_targets
                SET status = 'published',
                    platform_url = COALESCE(?, platform_url),
                    published_at = ?,
                    commit_state = 'confirmed',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE id = ?
                RETURNING *
                """,
                (live_url, now_utc, now_utc, target_id),
            ).fetchone()
            msg = f"User confirmed post is live ({live_url or 'no URL provided'})."
            to_s = JobStatus.PUBLISHED.value
        elif action == "repost":
            validate_transition(current, JobStatus.QUEUED)
            updated = conn.execute(
                """
                UPDATE post_targets
                SET status = 'queued',
                    commit_state = 'none',
                    session_uri_enc = NULL,
                    session_ref = NULL,
                    session_expires_at = NULL,
                    bytes_sent = 0,
                    next_retry_at = NULL,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE id = ?
                RETURNING *
                """,
                (now_utc, target_id),
            ).fetchone()
            msg = "User confirmed post is NOT live; reset session and re-queued."
            to_s = JobStatus.QUEUED.value
        elif action == "skip":
            validate_transition(current, JobStatus.SKIPPED)
            updated = conn.execute(
                """
                UPDATE post_targets
                SET status = 'skipped',
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE id = ?
                RETURNING *
                """,
                (now_utc, target_id),
            ).fetchone()
            msg = "User skipped needs_review target."
            to_s = JobStatus.SKIPPED.value
        else:
            raise ValueError(f"Unknown resolve action '{action}'. Use live, repost, or skip.")

        conn.execute(
            """
            INSERT INTO target_events
                (target_id, at, from_status, to_status, message, data_json)
            VALUES (?, ?, ?, ?, ?, NULL)
            """,
            (target_id, now_utc, current.value, to_s, msg),
        )
        assert updated is not None
        return _row_to_target(updated)


def _resolve_active_account_id_conn(
    conn: sqlite3.Connection, current_account_id: int, platform: Platform
) -> int:
    """If a target points to a disconnected placeholder, swap to the connected default."""
    cur = conn.execute(
        "SELECT id, external_id, status FROM accounts WHERE id = ?",
        (current_account_id,),
    ).fetchone()
    if cur is not None and str(cur["status"]) == AccountStatus.CONNECTED.value:
        return int(cur["id"])
    fallback = conn.execute(
        """
        SELECT id FROM accounts
        WHERE platform = ? AND status = 'connected'
        ORDER BY is_default DESC, id DESC LIMIT 1
        """,
        (platform.value,),
    ).fetchone()
    if fallback is not None:
        return int(fallback["id"])
    return current_account_id


def manual_retry_target(db_path: Path, target_id: str, *, now_utc: str) -> TargetRecord:
    """Re-queue a failed or paused target manually (auto-rebinds disconnected placeholder)."""
    with write_transaction(db_path) as conn:
        row = conn.execute("SELECT * FROM post_targets WHERE id = ?", (target_id,)).fetchone()
        if row is None:
            raise LookupError(f"Target '{target_id}' not found.")
        current = JobStatus(row["status"])
        validate_transition(current, JobStatus.QUEUED)
        if str(row["commit_state"]) == CommitState.SENT.value:
            raise ValueError(
                "Target has commit_state='sent' (it may already be live). "
                "Use 'resolve' after checking the platform instead of retrying."
            )
        new_account_id = _resolve_active_account_id_conn(
            conn, int(row["account_id"]), Platform(row["platform"])
        )
        updated = conn.execute(
            """
            UPDATE post_targets
            SET account_id = ?,
                status = 'queued',
                pause_reason = NULL,
                retry_count = 0,
                next_retry_at = NULL,
                last_error_code = NULL,
                last_error = NULL,
                lease_owner = NULL,
                lease_expires_at = NULL,
                updated_at = ?
            WHERE id = ?
            RETURNING *
            """,
            (new_account_id, now_utc, target_id),
        ).fetchone()
        rebind_note = (
            " (rebound to connected account)" if new_account_id != int(row["account_id"]) else ""
        )
        conn.execute(
            """
            INSERT INTO target_events
                (target_id, at, from_status, to_status, message, data_json)
            VALUES (?, ?, ?, 'queued', ?, NULL)
            """,
            (target_id, now_utc, current.value, f"Manually re-queued by user{rebind_note}."),
        )
        assert updated is not None
        return _row_to_target(updated)


def clone_targets_for_requeue(
    db_path: Path,
    *,
    source_post_id: str,
    target_ids: list[str] | None = None,
    new_post_id: str,
    new_idempotency_key: str,
    new_target_ids: list[str],
    now_utc: str,
) -> PostDetail:
    """Create a fresh queued post cloning failed/skipped targets without breaking SKIPPED history.

    Auto-rebinds any disconnected placeholder accounts to current connected default accounts
    and bypasses duplicate_warning because the user explicitly requested Retry / Repost.
    """
    with write_transaction(db_path) as conn:
        src_post = conn.execute("SELECT * FROM posts WHERE id = ?", (source_post_id,)).fetchone()
        if src_post is None:
            raise LookupError(f"Post '{source_post_id}' not found.")
        rows = conn.execute(
            "SELECT * FROM post_targets WHERE post_id = ? ORDER BY created_at ASC, id ASC",
            (source_post_id,),
        ).fetchall()
        chosen = [
            r
            for r in rows
            if str(r["status"]) in {"failed", "skipped"}
            and (target_ids is None or str(r["id"]) in target_ids)
        ]
        if not chosen:
            raise ValueError("No failed or skipped targets available to retry.")

        for r in chosen:
            if str(r["commit_state"]) == CommitState.SENT.value:
                raise ValueError(
                    "Target has commit_state='sent' (may already be live). "
                    "Use 'resolve' after checking the platform."
                )

        conn.execute(
            """
            INSERT INTO posts (
                id, idempotency_key, source, video_path, video_sha256, video_size,
                thumbnail_path, title, description, hashtags_json, privacy,
                ai_generated, probe_json, scheduled_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                new_post_id,
                new_idempotency_key,
                str(src_post["source"]),
                str(src_post["video_path"]),
                str(src_post["video_sha256"]),
                int(src_post["video_size"]),
                src_post["thumbnail_path"],
                str(src_post["title"]),
                str(src_post["description"]),
                str(src_post["hashtags_json"]),
                str(src_post["privacy"]),
                int(src_post["ai_generated"]),
                src_post["probe_json"],
                now_utc,
                now_utc,
            ),
        )

        for idx, r in enumerate(chosen):
            tid = new_target_ids[idx]
            plat = Platform(r["platform"])
            new_acc_id = _resolve_active_account_id_conn(conn, int(r["account_id"]), plat)
            rebound = (
                " (rebound to connected account)" if new_acc_id != int(r["account_id"]) else ""
            )
            conn.execute(
                """
                INSERT INTO post_targets (
                    id, post_id, account_id, platform, adapter, options_json,
                    dry_run, effective_privacy, status, pause_reason,
                    commit_state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', NULL, 'none', ?, ?)
                """,
                (
                    tid,
                    new_post_id,
                    new_acc_id,
                    plat.value,
                    str(r["adapter"]),
                    str(r["options_json"]),
                    int(r["dry_run"]),
                    r["effective_privacy"],
                    now_utc,
                    now_utc,
                ),
            )
            conn.execute(
                """
                INSERT INTO target_events
                    (target_id, at, from_status, to_status, message, data_json)
                VALUES (?, ?, NULL, 'queued', ?, NULL)
                """,
                (
                    tid,
                    now_utc,
                    f"Retried from post {source_post_id}{rebound}.",
                ),
            )
        detail = _load_post_detail_conn(conn, new_post_id)
        assert detail is not None
        return detail


def clear_target_by_id(db_path: Path, target_id: str) -> tuple[bool, bool]:
    """Delete one skipped/failed target (never touching disk files).

    Returns (deleted_target, deleted_parent_post). Refuses commit_state='sent' or active/published.
    """
    with write_transaction(db_path) as conn:
        row = conn.execute(
            "SELECT id, post_id, status, commit_state FROM post_targets WHERE id = ?",
            (target_id,),
        ).fetchone()
        if row is None:
            raise LookupError(f"Target '{target_id}' not found.")
        status = str(row["status"])
        if status not in {"skipped", "failed"}:
            raise ValueError(f"Cannot clear target in status '{status}'. Only skipped/failed.")
        if str(row["commit_state"]) == CommitState.SENT.value:
            raise ValueError(
                "Target has commit_state='sent' (may already be live). Resolve it first."
            )
        post_id = str(row["post_id"])
        conn.execute("DELETE FROM post_targets WHERE id = ?", (target_id,))
        rem = conn.execute(
            "SELECT COUNT(*) FROM post_targets WHERE post_id = ?", (post_id,)
        ).fetchone()
        deleted_post = False
        if rem is not None and int(rem[0]) == 0:
            conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
            deleted_post = True
        return True, deleted_post


def clear_post_if_cleanupable(db_path: Path, post_id: str) -> int:
    """Delete a post row (and cascaded targets/events) only when all targets are skipped/failed.

    Never touches video files on disk and refuses if any target has commit_state='sent'.
    """
    with write_transaction(db_path) as conn:
        exists = conn.execute("SELECT id FROM posts WHERE id = ?", (post_id,)).fetchone()
        if exists is None:
            raise LookupError(f"Post '{post_id}' not found.")
        rows = conn.execute(
            "SELECT status, commit_state FROM post_targets WHERE post_id = ?",
            (post_id,),
        ).fetchall()
        if any(str(r["status"]) not in {"skipped", "failed"} for r in rows):
            raise ValueError("Only posts whose targets are all skipped or failed can be cleared.")
        if any(str(r["commit_state"]) == CommitState.SENT.value for r in rows):
            raise ValueError(
                "Post has a target with commit_state='sent' (may already be live). "
                "Resolve it first."
            )
        conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
        return len(rows)


def clear_skipped_and_retried(db_path: Path) -> tuple[int, int]:
    """Delete all skipped targets plus failed targets from posts already retried into a new post.

    Deletes any post rows left with zero remaining targets. Never deletes disk files.
    Returns (deleted_targets, deleted_posts).
    """
    with write_transaction(db_path) as conn:
        ev_rows = conn.execute(
            "SELECT message FROM target_events WHERE message LIKE 'Retried from post %'"
        ).fetchall()
        retried_post_ids: set[str] = set()
        for r in ev_rows:
            msg = str(r["message"])
            rest = msg.removeprefix("Retried from post ").strip()
            pid = rest.split(" ", 1)[0].rstrip(".")
            if pid:
                retried_post_ids.add(pid)

        targets = conn.execute(
            "SELECT id, post_id, status, commit_state FROM post_targets"
        ).fetchall()
        to_delete: list[str] = []
        for t in targets:
            if str(t["commit_state"]) == CommitState.SENT.value:
                continue
            status = str(t["status"])
            if status == "skipped" or (
                status == "failed" and str(t["post_id"]) in retried_post_ids
            ):
                to_delete.append(str(t["id"]))

        for tid in to_delete:
            conn.execute("DELETE FROM post_targets WHERE id = ?", (tid,))

        empty_posts = conn.execute(
            """
            SELECT p.id FROM posts p
            LEFT JOIN post_targets t ON t.post_id = p.id
            WHERE t.id IS NULL
            """
        ).fetchall()
        for ep in empty_posts:
            conn.execute("DELETE FROM posts WHERE id = ?", (str(ep["id"]),))

        return len(to_delete), len(empty_posts)


def confirm_paused_target(
    db_path: Path,
    target_id: str,
    *,
    now_utc: str,
    mark_published: bool = False,
) -> TargetRecord:
    """Confirm a paused_user_action target (queue it, or mark TikTok draft published)."""
    with write_transaction(db_path) as conn:
        row = conn.execute("SELECT * FROM post_targets WHERE id = ?", (target_id,)).fetchone()
        if row is None:
            raise LookupError(f"Target '{target_id}' not found.")
        current = JobStatus(row["status"])
        if current != JobStatus.PAUSED_USER_ACTION:
            raise ValueError(
                f"Target '{target_id}' is '{current.value}', not 'paused_user_action'."
            )
        if mark_published:
            validate_transition(current, JobStatus.PUBLISHED, published_at=now_utc)
            updated = conn.execute(
                """
                UPDATE post_targets
                SET status = 'published',
                    pause_reason = NULL,
                    published_at = ?,
                    updated_at = ?
                WHERE id = ?
                RETURNING *
                """,
                (now_utc, now_utc, target_id),
            ).fetchone()
            msg = "User confirmed draft was published in app."
            to_s = JobStatus.PUBLISHED.value
        else:
            validate_transition(current, JobStatus.QUEUED)
            updated = conn.execute(
                """
                UPDATE post_targets
                SET status = 'queued',
                    pause_reason = NULL,
                    next_retry_at = NULL,
                    updated_at = ?
                WHERE id = ?
                RETURNING *
                """,
                (now_utc, target_id),
            ).fetchone()
            msg = "User confirmed paused action; queued for upload."
            to_s = JobStatus.QUEUED.value

        conn.execute(
            """
            INSERT INTO target_events
                (target_id, at, from_status, to_status, message, data_json)
            VALUES (?, ?, ?, ?, ?, NULL)
            """,
            (target_id, now_utc, current.value, to_s, msg),
        )
        assert updated is not None
        return _row_to_target(updated)


def record_api_usage(
    db_path: Path,
    *,
    platform: Platform,
    account_id: int | None,
    bucket: str,
    now_utc: str,
    amount: int = 1,
) -> None:
    with write_transaction(db_path) as conn:
        conn.execute(
            "INSERT INTO api_usage (platform, account_id, bucket, at, amount) "
            "VALUES (?, ?, ?, ?, ?)",
            (platform.value, account_id, bucket, now_utc, amount),
        )


def query_api_usage_since(
    db_path: Path,
    *,
    platform: Platform,
    bucket: str,
    since_utc: str,
    account_id: int | None = None,
) -> tuple[int, str | None]:
    """Return (sum_amount, oldest_at_utc) since since_utc."""
    with read_connection(db_path) as conn:
        if account_id is None:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(amount), 0) AS total, MIN(at) AS oldest
                FROM api_usage
                WHERE platform = ? AND bucket = ? AND at >= ?
                """,
                (platform.value, bucket, since_utc),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(amount), 0) AS total, MIN(at) AS oldest
                FROM api_usage
                WHERE platform = ? AND account_id = ? AND bucket = ? AND at >= ?
                """,
                (platform.value, account_id, bucket, since_utc),
            ).fetchone()
        if row is None:
            return 0, None
        return int(row["total"]), str(row["oldest"]) if row["oldest"] is not None else None


def get_inbox_file(db_path: Path, path: str) -> dict[str, Any] | None:
    with read_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM inbox_files WHERE path = ?", (path,)).fetchone()
        return dict(row) if row is not None else None


def upsert_inbox_file(
    db_path: Path,
    *,
    path: str,
    size: int,
    mtime_ns: int,
    state: str,
    post_id: str | None = None,
    error: str | None = None,
    now_utc: str,
) -> None:
    with write_transaction(db_path) as conn:
        conn.execute(
            """
            INSERT INTO inbox_files
                (path, size, mtime_ns, state, post_id, error, first_seen, last_change)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                size = excluded.size,
                mtime_ns = excluded.mtime_ns,
                state = excluded.state,
                post_id = COALESCE(excluded.post_id, inbox_files.post_id),
                error = excluded.error,
                last_change = excluded.last_change
            """,
            (path, size, mtime_ns, state, post_id, error, now_utc, now_utc),
        )


def list_targets_with_status(
    db_path: Path, statuses: tuple[JobStatus, ...]
) -> list[TargetRecord]:
    placeholders = ",".join("?" for _ in statuses)
    with read_connection(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM post_targets WHERE status IN ({placeholders}) ORDER BY updated_at DESC",
            tuple(s.value for s in statuses),
        ).fetchall()
        return [_row_to_target(r) for r in rows]


def read_target_events(db_path: Path, target_id: str) -> list[EventRecord]:
    with read_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM target_events WHERE target_id = ? ORDER BY id", (target_id,)
        ).fetchall()
        return [_row_to_event(r) for r in rows]
