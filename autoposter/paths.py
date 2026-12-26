"""Filesystem paths, local-disk verification, and binary lookup."""

from __future__ import annotations

import ctypes
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

DRIVE_REMOTE = 4


@dataclass(frozen=True, slots=True)
class DataPaths:
    root: Path
    db_path: Path
    logs_dir: Path
    backups_dir: Path
    diagnostics_dir: Path
    lock_path: Path


def app_root() -> Path:
    """Return the application root directory (works from source or frozen exe)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resolve_path(raw: str | Path, base: Path | None = None) -> Path:
    """Resolve a path relative to the app root unless it is already absolute."""
    path = Path(raw)
    if path.is_absolute():
        return path
    anchor = app_root() if base is None else base
    return (anchor / path).resolve()


def data_paths(data_dir: Path) -> DataPaths:
    """Build standard runtime paths under DATA_DIR."""
    root = data_dir
    return DataPaths(
        root=root,
        db_path=root / "app.db",
        logs_dir=root / "logs",
        backups_dir=root / "backups",
        diagnostics_dir=root / "diagnostics",
        lock_path=root / "engine.lock",
    )


def ensure_data_dirs(paths: DataPaths) -> None:
    """Create DATA_DIR subdirectories if they do not exist."""
    for directory in (paths.root, paths.logs_dir, paths.backups_dir, paths.diagnostics_dir):
        directory.mkdir(parents=True, exist_ok=True)


def is_network_path(path: Path) -> bool:
    """Return True if path points to a UNC share or mapped remote network drive.

    SQLite WAL does not work safely across network filesystems, so DATA_DIR must
    live on a local disk.
    """
    raw = str(path)
    normalized = raw.replace("/", "\\")
    if normalized.startswith("\\\\"):
        # Handle extended-length local paths like \\?\C:\foo separately from \\?\UNC\server\share
        upper = normalized.upper()
        if upper.startswith("\\\\?\\UNC\\") or upper.startswith("\\\\.\\UNC\\"):
            return True
        if not (upper.startswith("\\\\?\\") and len(upper) >= 6 and upper[5] == ":"):
            return True

    if sys.platform == "win32":
        resolved = str(path.resolve() if not normalized.startswith("\\\\?\\") else path)
        if len(resolved) >= 2 and resolved[1] == ":":
            drive_root = f"{resolved[0].upper()}:\\"
            drive_type = int(ctypes.windll.kernel32.GetDriveTypeW(drive_root))
            if drive_type == DRIVE_REMOTE:
                return True

    return False


def ensure_local_data_dir(data_dir: Path) -> None:
    """Raise ValueError if DATA_DIR points to a network path."""
    if is_network_path(data_dir):
        raise ValueError(
            f"DATA_DIR ({data_dir}) appears to be on a network share. "
            "SQLite WAL requires a local disk. Move DATA_DIR to a local drive "
            "(for example C:\\autoposter\\data); only INBOX_DIR may be on SMB."
        )


def ascii_temp_name(prefix: str = "tmp", suffix: str = "") -> str:
    """Return an ASCII-safe unique filename for temp files and HTTP upload fields."""
    safe_prefix = "".join(ch for ch in prefix if ch.isascii() and (ch.isalnum() or ch in "-_"))
    safe_suffix = "".join(ch for ch in suffix if ch.isascii() and (ch.isalnum() or ch in ".-_"))
    return f"{safe_prefix or 'tmp'}-{uuid4().hex}{safe_suffix}"


def find_binary(name: str, configured: str | None = None) -> Path | None:
    """Locate a CLI binary (e.g. ffprobe/ffmpeg): explicit path -> PATH -> ./bin."""
    if configured:
        explicit = Path(configured)
        if not explicit.is_absolute():
            explicit = resolve_path(explicit)
        return explicit if explicit.is_file() else None

    found_on_path = shutil.which(name)
    if found_on_path:
        return Path(found_on_path)

    exe_name = f"{name}.exe" if sys.platform == "win32" and not name.endswith(".exe") else name
    local_candidate = app_root() / "bin" / exe_name
    if local_candidate.is_file():
        return local_candidate
    return None


def free_disk_mb(path: Path) -> float:
    """Return free disk space (MiB) on the volume containing path."""
    probe = path.resolve()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    return usage.free / (1024 * 1024)
