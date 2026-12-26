"""Pure Studio Pro helpers: caption parser, spintax, slots, CSV, batch scan, AI suggest."""

from __future__ import annotations

import csv
import io
import random
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

_PINNED_RE = re.compile(
    r"^\s*(?:[-=]{2,}\s*)?(?:pinned\s+comment|first\s+comment|មតិដំបូង)\s*(?:[-=]{2,}|:)?\s*$",
    re.IGNORECASE,
)
_HASHTAG_TOKEN_RE = re.compile(r"#([^\s#]+)")
_SPINTAX_RE = re.compile(r"\{([^{}]+)\}")
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def parse_caption_txt(raw_text: str) -> dict[str, Any]:
    """Parse a creator .txt caption file cleanly.

    - Strips UTF-8 BOM and normalizes CRLF.
    - Extracts any `--- Pinned Comment ---` / `First Comment:` section into `first_comment`.
    - Deduplicates repeated identical lines (including duplicate hashtag blocks!).
    - Extracts unique hashtags without leading `#`.
    """
    text = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    lines = text.split("\n")
    body_lines: list[str] = []
    comment_lines: list[str] = []
    in_comment = False
    for line in lines:
        if not in_comment and _PINNED_RE.match(line):
            in_comment = True
            continue
        if in_comment:
            comment_lines.append(line)
        else:
            body_lines.append(line)

    # Deduplicate repeated hashtag-only lines and consecutive identical blank/text lines.
    seen_tag_lines: set[str] = set()
    cleaned_body: list[str] = []
    for line in body_lines:
        stripped = line.strip()
        if stripped and stripped.startswith("#"):
            tokens = _HASHTAG_TOKEN_RE.findall(stripped)
            if tokens:
                norm_key = " ".join(t.lower() for t in tokens)
                if norm_key in seen_tag_lines:
                    continue
                seen_tag_lines.add(norm_key)
        if not stripped and cleaned_body and not cleaned_body[-1].strip():
            continue
        cleaned_body.append(line)

    description = "\n".join(cleaned_body).strip()
    first_comment = "\n".join(comment_lines).strip()

    seen_tags: set[str] = set()
    hashtags: list[str] = []
    for tag in _HASHTAG_TOKEN_RE.findall(description):
        low = tag.lower()
        if low not in seen_tags:
            seen_tags.add(low)
            hashtags.append(tag)

    return {
        "description": description,
        "first_comment": first_comment,
        "hashtags": hashtags,
        "removed_duplicates": len(body_lines) - len(cleaned_body),
    }


def expand_spintax(text: str, *, seed_index: int = 0) -> str:
    """Expand `{option A|option B|option C}` deterministically for each Page index."""
    if not text or "{" not in text:
        return text

    def _pick(match: re.Match[str]) -> str:
        opts = [p.strip() for p in match.group(1).split("|") if p.strip()]
        if not opts:
            return match.group(0)
        return opts[seed_index % len(opts)]

    result = text
    for _ in range(5):
        updated = _SPINTAX_RE.sub(_pick, result)
        if updated == result:
            break
        result = updated
    return result


def vary_hashtags(tags: list[str], *, seed_index: int = 0) -> list[str]:
    """Keep order for index 0; deterministically shuffle for other Pages."""
    if len(tags) <= 1 or seed_index == 0:
        return list(tags)
    rng = random.Random(seed_index + 1337)
    out = list(tags)
    rng.shuffle(out)
    return out


def compute_next_slot(
    slots: list[dict[str, Any]],
    occupied_iso_utc: set[str],
    *,
    now_utc: datetime,
    tz_name: str = "Asia/Phnom_Penh",
    horizon_days: int = 30,
) -> str | None:
    """Return the next open enabled posting slot formatted as local ISO `YYYY-MM-DDTHH:MM`."""
    enabled = [s for s in slots if s.get("enabled", 1)]
    if not enabled:
        return None
    tz = ZoneInfo(tz_name)
    now_local = now_utc.astimezone(tz)
    occupied_local_keys: set[str] = set()
    for raw in occupied_iso_utc:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(tz)
            occupied_local_keys.add(dt.strftime("%Y-%m-%dT%H:%M"))
        except ValueError:
            occupied_local_keys.add(raw[:16])

    for day_offset in range(horizon_days + 1):
        day = now_local.date() + timedelta(days=day_offset)
        weekday = str(day.weekday())
        candidates: list[datetime] = []
        for s in enabled:
            days = {d.strip() for d in str(s.get("days_csv") or "0,1,2,3,4,5,6").split(",")}
            if weekday not in days:
                continue
            hhmm = str(s.get("time_hhmm") or "").strip()
            parts = hhmm.split(":")
            if len(parts) != 2:
                continue
            try:
                hh, mm = int(parts[0]), int(parts[1])
                dt = datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
            except ValueError:
                continue
            if dt > now_local + timedelta(minutes=2):
                candidates.append(dt)
        candidates.sort()
        for dt in candidates:
            key = dt.strftime("%Y-%m-%dT%H:%M")
            if key not in occupied_local_keys:
                return key
    return None


def is_within_night_window(now_hhmm: str, start_hhmm: str, end_hhmm: str) -> bool:
    """Return True if local HH:MM sits inside [start_hhmm, end_hhmm) (supports overnight)."""
    try:
        n_m = int(now_hhmm[:2]) * 60 + int(now_hhmm[3:5])
        s_m = int(start_hhmm[:2]) * 60 + int(start_hhmm[3:5])
        e_m = int(end_hhmm[:2]) * 60 + int(end_hhmm[3:5])
    except (ValueError, IndexError):
        return True
    if s_m == e_m:
        return True
    if s_m < e_m:
        return s_m <= n_m < e_m
    return n_m >= s_m or n_m < e_m


def build_csv_report(rows: list[dict[str, Any]], columns: list[str]) -> bytes:
    """Encode rows as UTF-8-SIG CSV so Excel renders Khmer script cleanly."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8-sig")


def scan_batch_folder(folder_path: Path) -> list[dict[str, Any]]:
    """Scan a local folder for video files paired with matching .txt captions & thumbnails."""
    if not folder_path.is_dir():
        raise FileNotFoundError(f"Folder not found: {folder_path}")
    items: list[dict[str, Any]] = []
    for entry in sorted(folder_path.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_file() or entry.suffix.lower() not in VIDEO_EXTS:
            continue
        if entry.parent.name.lower() == "posted":
            continue
        stem = entry.stem
        txt_file = entry.with_suffix(".txt")
        parsed: dict[str, Any] = {"description": "", "first_comment": "", "hashtags": []}
        caption_filename = ""
        if txt_file.is_file():
            raw = txt_file.read_text(encoding="utf-8", errors="replace")
            parsed = parse_caption_txt(raw)
            caption_filename = txt_file.name
        thumb_path = ""
        for ext in IMAGE_EXTS:
            cand = entry.with_suffix(ext)
            if cand.is_file():
                thumb_path = str(cand)
                break
        items.append(
            {
                "video_path": str(entry),
                "filename": entry.name,
                "size_mb": round(entry.stat().st_size / (1024 * 1024), 1),
                "title": stem.replace("_", " ").strip()[:100] or entry.name,
                "description": parsed["description"],
                "first_comment": parsed["first_comment"],
                "hashtags": parsed["hashtags"],
                "caption_filename": caption_filename,
                "thumbnail_path": thumb_path,
            }
        )
    return items


def detect_disk_cleanup_candidates(
    uploads_dir: Path, *, retention_days: int
) -> dict[str, Any]:
    """Inspect ONLY data/uploads/Posted/ for old uploaded copies (never user folders)."""
    posted_dir = uploads_dir / "Posted"
    cutoff = time.time() - max(1, retention_days) * 86400
    total_uploads_bytes = 0
    if uploads_dir.is_dir():
        for f in uploads_dir.rglob("*"):
            if f.is_file():
                total_uploads_bytes += f.stat().st_size
    old_files: list[dict[str, Any]] = []
    old_bytes = 0
    if posted_dir.is_dir():
        for f in sorted(posted_dir.iterdir()):
            if not f.is_file():
                continue
            st = f.stat()
            if st.st_mtime < cutoff:
                old_bytes += st.st_size
                old_files.append(
                    {
                        "name": f.name,
                        "path": str(f),
                        "size_mb": round(st.st_size / (1024 * 1024), 1),
                    }
                )
    return {
        "total_uploads_mb": round(total_uploads_bytes / (1024 * 1024), 1),
        "retention_days": retention_days,
        "candidate_count": len(old_files),
        "candidate_mb": round(old_bytes / (1024 * 1024), 1),
        "candidates": old_files,
    }


def validate_preflight_summary(
    *,
    width: int | None,
    height: int | None,
    duration_sec: float | None,
    has_audio: bool,
    size_bytes: int,
) -> dict[str, Any]:
    """Build friendly Reel/Short/Video preflight checks & warnings."""
    badges: list[str] = []
    warnings: list[str] = []
    if width and height:
        ratio = width / height
        if 0.50 <= ratio <= 0.65:
            badges.append("9:16 Reel/Short OK")
        elif 1.65 <= ratio <= 1.85:
            badges.append("16:9 Landscape")
            warnings.append("16:9 video will be cropped/letterboxed on Reels/TikTok.")
        else:
            badges.append(f"{width}x{height}")
    if duration_sec is not None:
        if duration_sec > 90:
            warnings.append(f"Duration {duration_sec:.0f}s exceeds 90s classic Reel limit.")
        if duration_sec < 3:
            warnings.append("Video shorter than 3s may be rejected by Reels/TikTok.")
    if not has_audio:
        warnings.append("No audio track detected.")
    size_mb = size_bytes / (1024 * 1024)
    if size_mb > 300:
        warnings.append(
            f"Large file ({size_mb:.0f} MiB) — consider Smart Compress for faster upload."
        )
    return {"badges": badges, "warnings": warnings, "size_mb": round(size_mb, 1)}


def _offline_khmer_suggestion(topic: str, page_name: str) -> dict[str, Any]:
    clean = topic.strip() or "វីដេអូថ្មី"
    brand_tag = re.sub(r"[^A-Za-z0-9\u1780-\u17FF]+", "", page_name) or "Cambodia"
    return {
        "title": f"💡 {clean[:72]}",
        "description": (
            f"💡 {clean}\n\n"
            f"✨ សង្ឃឹមថាវីដេអូខ្លីនេះផ្ដល់គំនិត និងចំណេះដឹងល្អៗដល់អ្នកទាំងអស់គ្នា!\n"
            f"👉 ចុច Follow {page_name or 'Page'} ដើម្បីទស្សនាភាគបន្តរាល់ថ្ងៃ!"
        ),
        "hashtags": [brand_tag, "រឿងអប់រំ", "ចំណេះដឹងថ្មី", "KhmerReels", "Cambodia"],
        "first_comment": (
            f"💬 តើអ្នកយល់យ៉ាងណាចំពោះ «{clean[:40]}»? "
            f"ចែករំលែកមតិក្នុង Comment ខាងក្រោម! 👇"
        ),
        "provider": "offline",
    }


async def suggest_caption_with_ai(
    *,
    topic: str,
    page_name: str,
    ai_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Generate Khmer title/caption/hashtags/first_comment via user AI key or offline template."""
    provider = str(ai_cfg.get("provider") or "offline").lower()
    api_key = str(ai_cfg.get("api_key") or "").strip()
    if provider == "offline" or (provider in {"openai", "gemini"} and not api_key):
        return _offline_khmer_suggestion(topic, page_name)

    prompt = (
        f"Write a short catchy Khmer social-media post pack for Page '{page_name}' "
        f"about: {topic}.\n"
        "Return strict plain text with 4 lines starting with:\n"
        "TITLE: ...\nDESCRIPTION: ...\nHASHTAGS: tag1, tag2, tag3, tag4, tag5\nCOMMENT: ..."
    )
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            if provider == "gemini":
                model = str(ai_cfg.get("model") or "gemini-2.0-flash")
                url = (
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model}:generateContent"
                )
                resp = await client.post(
                    url,
                    params={"key": api_key},
                    json={"contents": [{"parts": [{"text": prompt}]}]},
                )
                resp.raise_for_status()
                text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            elif provider == "ollama":
                endpoint = str(ai_cfg.get("endpoint") or "http://127.0.0.1:11434").rstrip("/")
                model = str(ai_cfg.get("model") or "llama3.2")
                resp = await client.post(
                    f"{endpoint}/api/generate",
                    json={"model": model, "prompt": prompt, "stream": False},
                )
                resp.raise_for_status()
                text = str(resp.json().get("response") or "")
            else:
                model = str(ai_cfg.get("model") or "gpt-4o-mini")
                endpoint = str(ai_cfg.get("endpoint") or "https://api.openai.com/v1").rstrip("/")
                resp = await client.post(
                    f"{endpoint}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={"model": model, "messages": [{"role": "user", "content": prompt}]},
                )
                resp.raise_for_status()
                text = resp.json()["choices"][0]["message"]["content"]
    except Exception:
        fallback = _offline_khmer_suggestion(topic, page_name)
        fallback["note"] = "AI endpoint unreachable; used smart offline Khmer template."
        return fallback

    title = f"💡 {topic[:72]}"
    desc = text.strip()
    tags: list[str] = []
    comment = ""
    for line in text.splitlines():
        if line.startswith("TITLE:"):
            title = line.removeprefix("TITLE:").strip()[:100]
        elif line.startswith("DESCRIPTION:"):
            desc = line.removeprefix("DESCRIPTION:").strip()
        elif line.startswith("HASHTAGS:"):
            raw_tags = line.removeprefix("HASHTAGS:").split(",")
            tags = [t.lstrip("#").strip() for t in raw_tags if t.strip()]
        elif line.startswith("COMMENT:"):
            comment = line.removeprefix("COMMENT:").strip()
    if not tags:
        tags = _offline_khmer_suggestion(topic, page_name)["hashtags"]
    return {
        "title": title,
        "description": desc,
        "hashtags": tags,
        "first_comment": comment,
        "provider": provider,
    }
