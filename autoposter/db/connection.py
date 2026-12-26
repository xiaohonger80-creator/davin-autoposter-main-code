"""SQLite connection management, pragmas, schema init, and online backup."""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from autoposter.paths import ascii_temp_name, ensure_local_data_dir

SCHEMA_VERSION = 1
_SCHEMA_FILE = Path(__file__).with_name("schema.sql")


def open_connection(db_path: Path) -> sqlite3.Connection:
    """Open a SQLite connection and apply required WAL/safety pragmas."""
    ensure_local_data_dir(db_path.parent)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    # Set busy_timeout first so concurrent writers wait during WAL negotiation.
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    for attempt in range(5):
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 4:
                conn.close()
                raise
            time.sleep(0.05 * (attempt + 1))
    return conn


@contextmanager
def read_connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Yield a short-lived connection for read-only queries."""
    conn = open_connection(db_path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_transaction(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Yield a connection inside BEGIN IMMEDIATE; commit or roll back and close."""
    conn = open_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        yield conn
        conn.execute("COMMIT;")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()


def init_db(db_path: Path, now_utc: str) -> bool:
    """Initialize schema version 1 if not already present.

    Returns True if the database was newly initialized, False if already initialized.
    """
    ensure_local_data_dir(db_path.parent)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    schema_sql = _SCHEMA_FILE.read_text(encoding="utf-8")

    conn = open_connection(db_path)
    try:
        existing = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
        ).fetchone()
        if existing is not None:
            row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
            if row is not None and row["v"] is not None:
                return False
        conn.executescript(schema_sql)
        conn.execute("BEGIN IMMEDIATE;")
        try:
            conn.execute(
                "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                (SCHEMA_VERSION, now_utc),
            )
            conn.execute("COMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        return True
    finally:
        conn.close()


def backup_db(db_path: Path, dest_path: Path) -> Path:
    """Create a consistent backup using SQLite's online backup API.

    Never copies the raw .db file directly, so active WAL state is preserved.
    """
    if not db_path.is_file():
        raise FileNotFoundError(
            f"Database file not found at {db_path}. Run 'python -m autoposter init-db' first."
        )
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.parent / ascii_temp_name(prefix="backup", suffix=".db.tmp")

    src = open_connection(db_path)
    dst: sqlite3.Connection | None = None
    try:
        dst = sqlite3.connect(str(tmp_path), timeout=5.0)
        src.backup(dst)
        dst.close()
        dst = None
    except BaseException:
        if dst is not None:
            dst.close()
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    finally:
        src.close()

    os.replace(tmp_path, dest_path)
    return dest_path
