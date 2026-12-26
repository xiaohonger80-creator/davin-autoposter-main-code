"""Direct-from-PC video uploaders & TikTok Direct Post compliance validator.

Contains NO OAuth client secrets; accepts only short-lived user/page access tokens
fetched on demand from the central HTTPS Auth Relay Server.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

GRAPH_VERSION = "v27.0"
MIB = 1024 * 1024


class TikTokDirectPostOptions(BaseModel):
    """Strict payload matching TikTok Content Sharing Guidelines for App Audit."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="", max_length=2200)
    privacy_level: str = ""
    allow_comment: bool = False
    allow_duet: bool = False
    allow_stitch: bool = False
    commercial_content_toggle: bool = False
    brand_organic_toggle: bool = False
    brand_content_toggle: bool = False
    is_aigc: bool = False
    consent_confirmed: bool = False
    video_duration_seconds: float | None = None


def validate_tiktok_direct_post_options(
    opts: TikTokDirectPostOptions,
    creator_info: dict[str, Any],
) -> list[str]:
    """Return human-readable compliance errors; empty list means compliant."""
    errors: list[str] = []
    allowed_privacy = [str(p) for p in creator_info.get("privacy_level_options") or []]
    if not opts.privacy_level:
        errors.append("Select a TikTok privacy level explicitly (no default allowed).")
    elif allowed_privacy and opts.privacy_level not in allowed_privacy:
        errors.append(
            f"Privacy level '{opts.privacy_level}' is not permitted for this creator."
        )

    if opts.allow_comment and bool(creator_info.get("comment_disabled")):
        errors.append("Comments are disabled by this creator's TikTok settings.")
    if opts.allow_duet and bool(creator_info.get("duet_disabled")):
        errors.append("Duet is disabled by this creator's TikTok settings.")
    if opts.allow_stitch and bool(creator_info.get("stitch_disabled")):
        errors.append("Stitch is disabled by this creator's TikTok settings.")

    if opts.commercial_content_toggle and not (
        opts.brand_organic_toggle or opts.brand_content_toggle
    ):
        errors.append(
            "When commercial content disclosure is enabled, choose 'Your brand' "
            "and/or 'Branded content'."
        )
    if opts.brand_content_toggle and opts.privacy_level == "SELF_ONLY":
        errors.append("Branded content cannot be posted with SELF_ONLY (private) visibility.")

    max_dur = creator_info.get("max_video_post_duration_sec")
    if (
        max_dur is not None
        and opts.video_duration_seconds is not None
        and opts.video_duration_seconds > float(max_dur)
    ):
        errors.append(
            f"Video duration ({opts.video_duration_seconds:.1f}s) exceeds creator limit "
            f"({float(max_dur):.0f}s)."
        )

    if not opts.consent_confirmed:
        errors.append(
            "Confirm TikTok's Music Usage & Content Publishing consent before posting."
        )
    return errors


def compose_caption(title: str, description: str, hashtags: list[str]) -> str:
    parts: list[str] = []
    ct = title.strip()
    cd = description.strip()
    if ct and not cd.startswith(ct):
        parts.append(ct)
    if cd:
        parts.append(cd)
    text = "\n\n".join(parts)
    seen: set[str] = set()
    tags: list[str] = []
    for raw in hashtags:
        clean = raw.strip().lstrip("#").strip()
        if not clean or clean.lower() in seen:
            continue
        seen.add(clean.lower())
        tok = f"#{clean}"
        if tok.lower() not in text.lower():
            tags.append(tok)
    if tags:
        text = f"{text}\n\n{' '.join(tags)}" if text else " ".join(tags)
    return text


async def upload_facebook_reel_direct(
    client: httpx.AsyncClient,
    *,
    page_id: str,
    page_access_token: str,
    video_path: Path,
    caption: str,
    publish_state: str = "DRAFT",
    graph_base: str = "https://graph.facebook.com",
    video_base: str = "https://graph-video.facebook.com",
    graph_version: str = GRAPH_VERSION,
) -> dict[str, Any]:
    """Direct 3-step Facebook Page Reel upload from user's PC."""
    size = video_path.stat().st_size
    start_resp = await client.post(
        f"{graph_base.rstrip('/')}/{graph_version}/{page_id}/video_reels",
        data={"upload_phase": "start", "access_token": page_access_token},
    )
    start_resp.raise_for_status()
    start_data = start_resp.json()
    video_id = str(start_data["video_id"])
    upload_url = str(
        start_data.get("upload_url")
        or f"{video_base.rstrip('/')}/rupload/{graph_version}/{video_id}"
    )

    with video_path.open("rb") as fh:
        raw = fh.read()
    up_resp = await client.post(
        upload_url,
        content=raw,
        headers={
            "Authorization": f"OAuth {page_access_token}",
            "offset": "0",
            "file_size": str(size),
            "Content-Type": "application/octet-stream",
        },
    )
    up_resp.raise_for_status()

    finish_resp = await client.post(
        f"{graph_base.rstrip('/')}/{graph_version}/{page_id}/video_reels",
        data={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": publish_state,
            "description": caption,
            "access_token": page_access_token,
        },
    )
    finish_resp.raise_for_status()
    return {
        "video_id": video_id,
        "url": f"https://www.facebook.com/reel/{video_id}",
        "state": publish_state,
    }


async def upload_youtube_direct(
    client: httpx.AsyncClient,
    *,
    access_token: str,
    video_path: Path,
    title: str,
    description: str,
    privacy_status: str = "private",
    made_for_kids: bool = False,
    ai_generated: bool = False,
    upload_base: str = "https://www.googleapis.com",
) -> dict[str, Any]:
    """Direct resumable YouTube upload from user's PC (explicit privacy + flags)."""
    size = video_path.stat().st_size
    init_resp = await client.post(
        f"{upload_base.rstrip('/')}/upload/youtube/v3/videos",
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers={
            "Authorization": f"Bearer {access_token}",
            "X-Upload-Content-Length": str(size),
            "X-Upload-Content-Type": "video/mp4",
            "Content-Type": "application/json; charset=UTF-8",
        },
        json={
            "snippet": {"title": title[:100], "description": description},
            "status": {
                "privacyStatus": privacy_status,
                "selfDeclaredMadeForKids": made_for_kids,
                "containsSyntheticMedia": ai_generated,
            },
        },
    )
    init_resp.raise_for_status()
    session_uri = init_resp.headers.get("Location")
    if not session_uri:
        raise RuntimeError("YouTube resumable init did not return Location header.")

    with video_path.open("rb") as fh:
        raw = fh.read()
    put_resp = await client.put(
        session_uri,
        content=raw,
        headers={"Content-Type": "video/mp4", "Content-Length": str(size)},
    )
    put_resp.raise_for_status()
    vid = str(put_resp.json()["id"])
    return {"video_id": vid, "url": f"https://www.youtube.com/watch?v={vid}"}


async def upload_tiktok_direct_post(
    client: httpx.AsyncClient,
    *,
    access_token: str,
    video_path: Path,
    opts: TikTokDirectPostOptions,
    creator_info: dict[str, Any],
    api_base: str = "https://open.tiktokapis.com",
) -> dict[str, Any]:
    """Compliant TikTok Direct Post upload from user's PC."""
    errors = validate_tiktok_direct_post_options(opts, creator_info)
    if errors:
        raise ValueError("; ".join(errors))

    size = video_path.stat().st_size
    init_body: dict[str, Any] = {
        "post_info": {
            "title": opts.title,
            "privacy_level": opts.privacy_level,
            "disable_comment": not opts.allow_comment,
            "disable_duet": not opts.allow_duet,
            "disable_stitch": not opts.allow_stitch,
            "brand_content_toggle": opts.brand_content_toggle,
            "brand_organic_toggle": opts.brand_organic_toggle,
            "is_aigc": opts.is_aigc,
        },
        "source_info": {
            "source": "FILE_UPLOAD",
            "video_size": size,
            "chunk_size": size,
            "total_chunk_count": 1,
        },
    }
    init_resp = await client.post(
        f"{api_base.rstrip('/')}/v2/post/publish/video/init/",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        json=init_body,
    )
    init_resp.raise_for_status()
    payload = init_resp.json()
    err = payload.get("error") or {}
    if err.get("code") and err.get("code") != "ok":
        raise RuntimeError(f"TikTok init error ({err['code']}): {err.get('message', '')}")
    data = payload["data"]
    upload_url = str(data["upload_url"])
    publish_id = str(data["publish_id"])

    with video_path.open("rb") as fh:
        raw = fh.read()
    put_resp = await client.put(
        upload_url,
        content=raw,
        headers={
            "Content-Type": "video/mp4",
            "Content-Range": f"bytes 0-{size - 1}/{size}",
            "Content-Length": str(size),
        },
    )
    put_resp.raise_for_status()
    return {"publish_id": publish_id}
