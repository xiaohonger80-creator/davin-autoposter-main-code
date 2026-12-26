"""Rich Telegram Bot notification backend with full multi-platform post details & emojis."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from autoposter.core.models import JobStatus, Platform, TargetRecord
from autoposter.db import repo
from autoposter.logging_setup import register_secret

_EVENT_HEADERS: dict[str, str] = {
    "published": "🎉🚀 DAVIN AUTOPOSTER — PUBLISHED! ✅",
    "failed": "❌🚨 DAVIN AUTOPOSTER — FAILED! 💔",
    "needs_review": "⚠️🕵️ DAVIN AUTOPOSTER — NEEDS REVIEW!",
    "paused_user_action": "⏸️👋 DAVIN AUTOPOSTER — ACTION NEEDED!",
}

_PLATFORM_BADGE: dict[Platform, str] = {
    Platform.YOUTUBE: "▶️ YouTube",
    Platform.FACEBOOK: "📘 Facebook",
    Platform.TIKTOK: "🎵 TikTok",
}

_STATUS_EMOJI: dict[JobStatus, str] = {
    JobStatus.DRAFT: "📝",
    JobStatus.QUEUED: "⏳",
    JobStatus.VALIDATING: "🔍",
    JobStatus.UPLOADING: "⬆️",
    JobStatus.PROCESSING: "⚙️",
    JobStatus.PUBLISHED: "✅",
    JobStatus.PAUSED_USER_ACTION: "⏸️",
    JobStatus.NEEDS_REVIEW: "⚠️",
    JobStatus.FAILED: "❌",
    JobStatus.SKIPPED: "⏭️",
}


def _normalize_url(url: str | None) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if raw.startswith("/"):
        return f"https://www.facebook.com{raw}"
    if raw.startswith(("https://", "http://")):
        return raw
    return ""


def _fmt_size(size_bytes: int) -> str:
    return f"{size_bytes / (1024 * 1024):.1f} MiB"


def _build_rich_text(
    event: str,
    message: str,
    target: TargetRecord | None,
    *,
    db_path: Path | None = None,
) -> str:
    header = _EVENT_HEADERS.get(event.lower(), f"🔔✨ {event}")
    lines: list[str] = [header, "━━━━━━━━━━━━━━━━━━"]

    detail = None
    accounts_map: dict[int, str] = {}
    if target is not None and db_path is not None and db_path.is_file():
        try:
            detail = repo.get_post_detail(db_path, target.post_id)
            accounts_map = {a.id: a.display_name for a in repo.list_accounts(db_path)}
        except Exception:
            detail = None

    if target is not None:
        plat = _PLATFORM_BADGE.get(target.platform, f"🌐 {target.platform.value}")
        acc_name = accounts_map.get(target.account_id) or str(target.account_id)
        st_ico = _STATUS_EMOJI.get(target.status, "•")
        if detail is not None:
            lines.append(f"🎬 Title: {detail.post.title}")
        lines.append(f"📡 Platform: {plat}")
        lines.append(f"👤 Account: {acc_name}")
        lines.append(f"📌 Status: {st_ico} {target.status.value}")
        req_priv = detail.post.privacy.value if detail is not None else "-"
        eff_priv = target.effective_privacy or "-"
        lines.append(f"🔒 Privacy: {req_priv} → {eff_priv}")
        if detail is not None:
            lines.append(f"📦 Size: {_fmt_size(detail.post.video_size)}")
            lines.append(f"🗓️ Schedule: {detail.post.scheduled_at or 'ASAP ⚡'}")
            if detail.post.hashtags:
                tags_str = " ".join(f"#{h.lstrip('#')}" for h in detail.post.hashtags[:10])
                lines.append(f"🏷️ Tags: {tags_str}")
        if target.published_at:
            lines.append(f"🕐 Published: {target.published_at}")
        live_url = _normalize_url(target.platform_url)
        if live_url:
            lines.append(f"🔗 Link: {live_url}")
        if target.platform_post_id:
            lines.append(f"🆔 Post ID: {target.platform_post_id}")
        if target.last_error:
            lines.append(f"💥 Error: {target.last_error}")

        # Full cross-platform progress table for this video!
        if detail is not None and detail.targets:
            lines.append("")
            lines.append("📊 All Platforms Status:")
            for item in detail.targets:
                i_ico = _STATUS_EMOJI.get(item.status, "•")
                i_plat = _PLATFORM_BADGE.get(item.platform, item.platform.value)
                i_acc = accounts_map.get(item.account_id) or str(item.account_id)
                i_url = _normalize_url(item.platform_url)
                row = f"  {i_ico} {i_plat} · {i_acc}: {item.status.value}"
                if i_url:
                    row += f"\n     🔗 {i_url}"
                lines.append(row)

    if message:
        lines.append("")
        lines.append(f"📝 Note: {message}")

    if target is not None and target.options.get("caption"):
        lines.append("")
        lines.append("📋 Caption (copy for TikTok):")
        lines.append(str(target.options["caption"]))

    lines.append("━━━━━━━━━━━━━━━━━━")
    lines.append("🤖 Sent by DAVIN Autoposter Studio")

    text = "\n".join(lines)
    if len(text) > 4000:
        text = text[:3960] + "\n… (truncated)"
    return text


class TelegramNotifier:
    """Sends rich UTF-8 emoji alerts via Telegram Bot API; silently disabled if unconfigured."""

    def __init__(
        self,
        bot_token: str | None,
        chat_id: str | None,
        *,
        db_path: Path | None = None,
        api_base: str = "https://api.telegram.org",
    ) -> None:
        self._token = bot_token
        self._chat_id = chat_id
        self._db_path = db_path
        self._api_base = api_base.rstrip("/")
        if bot_token:
            register_secret(bot_token)

    async def send(self, event: str, message: str, target: TargetRecord | None = None) -> None:
        if not self._token or not self._chat_id:
            return
        text = _build_rich_text(event, message, target, db_path=self._db_path)
        payload: dict[str, Any] = {
            "chat_id": self._chat_id,
            "text": text,
            "disable_web_page_preview": False,
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{self._api_base}/bot{self._token}/sendMessage",
                json=payload,
            )
            resp.raise_for_status()
