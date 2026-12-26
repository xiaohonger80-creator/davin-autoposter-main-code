"""SHA-256 integrity manifest generator & verifier for Desktop Client runtime files.

Detects accidental corruption or unauthorized modification of app files inside the
desktop client directory (never scans unrelated user files on the PC).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

TRACKED_SUFFIXES = {".py", ".js", ".html", ".css"}
MANIFEST_FILENAME = "integrity_manifest.json"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_file_hashes(root_dir: Path) -> dict[str, str]:
    """Return sorted relative POSIX path -> SHA-256 hash map for app runtime files."""
    hashes: dict[str, str] = {}
    for p in sorted(root_dir.rglob("*")):
        if not p.is_file():
            continue
        if "__pycache__" in p.parts:
            continue
        if p.name == MANIFEST_FILENAME:
            continue
        if p.suffix.lower() not in TRACKED_SUFFIXES:
            continue
        rel = p.relative_to(root_dir).as_posix()
        hashes[rel] = _sha256_file(p)
    return hashes


def write_manifest(root_dir: Path, out_path: Path | None = None) -> Path:
    dest = out_path or (root_dir / MANIFEST_FILENAME)
    hashes = compute_file_hashes(root_dir)
    dest.write_text(json.dumps({"version": 1, "files": hashes}, indent=2), encoding="utf-8")
    return dest


def verify_manifest(root_dir: Path, manifest_path: Path | None = None) -> dict[str, Any]:
    """Compare current app files against integrity_manifest.json.

    Returns dict with keys: ok, manifest_present, modified, added, deleted.
    """
    mpath = manifest_path or (root_dir / MANIFEST_FILENAME)
    if not mpath.is_file():
        return {
            "ok": True,
            "manifest_present": False,
            "modified": [],
            "added": [],
            "deleted": [],
        }
    try:
        payload = json.loads(mpath.read_text(encoding="utf-8"))
        expected_raw = payload.get("files")
        if not isinstance(expected_raw, dict):
            raise ValueError("Invalid manifest files object")
        expected = {str(k): str(v) for k, v in expected_raw.items()}
    except Exception:
        return {
            "ok": False,
            "manifest_present": True,
            "modified": [MANIFEST_FILENAME],
            "added": [],
            "deleted": [],
        }

    actual = compute_file_hashes(root_dir)
    modified = sorted(k for k in expected if k in actual and actual[k] != expected[k])
    deleted = sorted(k for k in expected if k not in actual)
    added = sorted(k for k in actual if k not in expected)
    ok = not (modified or deleted or added)
    return {
        "ok": ok,
        "manifest_present": True,
        "modified": modified,
        "added": added,
        "deleted": deleted,
    }
